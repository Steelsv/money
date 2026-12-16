from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import json
import logging
import re
import time
from typing import Any, Dict, FrozenSet, List, Optional, Sequence
import weakref

import httpx

from src.config import settings
from src.vacancies.models import NormalizedVacancy
from src.vacancies.storage import BlocklistRule, VacancyStorage, get_vacancy_storage

logger = logging.getLogger(__name__)


class LLMDailyQuota:
    """UTC-day LLM call quota counter to protect free-tier API limits."""

    def __init__(self) -> None:
        self._utc_day: date = datetime.now(timezone.utc).date()
        self._count: int = 0

    def _sync_day(self, now_utc: Optional[datetime] = None) -> None:
        today = (now_utc or datetime.now(timezone.utc)).date()
        if today != self._utc_day:
            self._utc_day = today
            self._count = 0

    def can_consume(self, limit: int, now_utc: Optional[datetime] = None) -> bool:
        self._sync_day(now_utc)
        if limit <= 0:
            return False
        return self._count < limit

    def consume(self, now_utc: Optional[datetime] = None) -> int:
        self._sync_day(now_utc)
        self._count += 1
        return self._count

    def current_count(self, now_utc: Optional[datetime] = None) -> int:
        self._sync_day(now_utc)
        return self._count

    def reset(self) -> None:
        self._utc_day = datetime.now(timezone.utc).date()
        self._count = 0

    def set_count(self, count: int, utc_day: Optional[date] = None) -> None:
        self._utc_day = utc_day or datetime.now(timezone.utc).date()
        self._count = max(0, int(count))

    async def sync_from_storage(
        self,
        storage: Optional[Any],
        now_utc: Optional[datetime] = None,
        model: Optional[str] = None,
    ) -> int:
        today = (now_utc or datetime.now(timezone.utc)).date()
        self._sync_day(now_utc)
        if storage is None:
            return self._count
        target_model = (model or "").strip()
        try:
            if target_model and hasattr(storage, "get_llm_model_daily_usage"):
                count = await storage.get_llm_model_daily_usage(today, target_model)
            else:
                count = await storage.get_llm_daily_usage(today)
            self.set_count(count, today)
        except Exception as exc:
            logger.warning(f"[antifraud] Failed to load llm_daily_usage from DB: {exc}")
        return self._count

    async def consume_persistent(
        self,
        storage: Optional[Any] = None,
        now_utc: Optional[datetime] = None,
        model: Optional[str] = None,
    ) -> int:
        today = (now_utc or datetime.now(timezone.utc)).date()
        new_count = self.consume(now_utc)
        target_storage = storage if storage is not None else get_vacancy_storage()
        target_model = (model or "").strip()
        if target_storage is not None:
            try:
                if target_model and hasattr(target_storage, "increment_llm_model_daily_usage"):
                    db_count = await target_storage.increment_llm_model_daily_usage(today, target_model)
                else:
                    db_count = await target_storage.increment_llm_daily_usage(today)
                if db_count > self._count:
                    self._count = int(db_count)
                return self._count
            except Exception as exc:
                logger.warning(f"[antifraud] Failed to persist llm_daily_usage to DB: {exc}")
        return new_count


LLM_DAILY_QUOTA = LLMDailyQuota()
FL_LLM_DAILY_QUOTA = LLMDailyQuota()
TARGET_LLM_CATEGORIES: FrozenSet[str] = frozenset({"support_chat", "moderator", "assistant"})

GROQ_MIN_INTERVAL_SEC = 6.2
_GROQ_RATE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)
_GROQ_LAST_CALL_MONOTONIC: float = 0.0
_GROQ_LAST_CALL_MONOTONIC_BY_MODEL: Dict[str, float] = {}


def _get_groq_rate_lock(model_key: str = "default") -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks_by_model = _GROQ_RATE_LOCKS.get(loop)
    if locks_by_model is None:
        locks_by_model = {}
        _GROQ_RATE_LOCKS[loop] = locks_by_model
    lock = locks_by_model.get(model_key)
    if lock is None:
        lock = asyncio.Lock()
        locks_by_model[model_key] = lock
    return lock


def _parse_retry_after_seconds(headers: Any, default_sec: float = 4.0, max_sec: float = 10.0) -> float:
    raw = None
    if headers is not None:
        raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is not None:
        try:
            val = float(str(raw).strip())
            if val > 0:
                return min(val, max_sec)
        except (ValueError, TypeError):
            pass
    return min(default_sec, max_sec)


async def groq_chat_completion_with_retry(
    client: httpx.AsyncClient,
    endpoint: str,
    payload: Dict[str, Any],
    api_key: str,
    timeout: float = 15.0,
    min_interval_sec: Optional[float] = None,
) -> httpx.Response:
    """Send POST to Groq chat/completions with per-model throttling and 1 retry on HTTP 429."""
    global _GROQ_LAST_CALL_MONOTONIC
    effective_min_interval = GROQ_MIN_INTERVAL_SEC if min_interval_sec is None else min_interval_sec
    model_key = str(payload.get("model") or "default").strip() or "default"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async def _throttled_post() -> httpx.Response:
        global _GROQ_LAST_CALL_MONOTONIC
        lock = _get_groq_rate_lock(model_key)
        async with lock:
            now = time.monotonic()
            last_ts = _GROQ_LAST_CALL_MONOTONIC_BY_MODEL.get(model_key, 0.0)
            if last_ts > 0.0 and effective_min_interval > 0.0:
                elapsed = now - last_ts
                if elapsed < effective_min_interval:
                    await asyncio.sleep(effective_min_interval - elapsed)
            ts_after = time.monotonic()
            _GROQ_LAST_CALL_MONOTONIC_BY_MODEL[model_key] = ts_after
            _GROQ_LAST_CALL_MONOTONIC = ts_after
        return await client.post(
            endpoint,
            json=payload,
            headers=headers,
            timeout=timeout,
        )

    resp = await _throttled_post()
    if resp.status_code == 429:
        wait_sec = _parse_retry_after_seconds(resp.headers, default_sec=4.0, max_sec=10.0)
        logger.warning(f"[groq] HTTP 429 rate limit hit; retrying once after {wait_sec:.1f}s")
        await asyncio.sleep(wait_sec)
        resp = await _throttled_post()
    return resp


@dataclass
class BaitAnalysis:
    bait_score: int
    bait_verdict: str  # "clean" | "suspect" | "rejected"
    bait_reasons: List[str] = field(default_factory=list)
    has_calls: bool = False
    has_sales: bool = False
    is_courier_or_field: bool = False
    llm_checked: bool = False


_CLAUSE_SPLIT_RE = re.compile(r"[.!?;:\n]+")
_WORD_RE = re.compile(r"[a-zа-я0-9-]+")
_NEGATION_RE = re.compile(
    r"\b("
    r"без|не|нет|отсутств\w*|никаких|исключен\w*|"
    r"исключительно\s+в\s+(?:чат\w*|переписк\w*)|"
    r"только\s+(?:в\s+)?(?:чат\w*|переписк\w*)|"
    r"не\s+нужно|не\s+требуется|не\s+предусмотрен\w*|не\s+входит"
    r")\b"
)

_EXPLICIT_NO_CALLS_OR_SALES_RE = re.compile(
    r"\b("
    r"без\s+(?:исходящих\s+|входящих\s+|холодных\s+)?звонков|"
    r"без\s+обзвон\w*|без\s+голос\w*|не\s+нужно\s+звонить|"
    r"без\s+(?:активных\s+|холодных\s+)?продаж|"
    r"только\s+(?:в\s+)?чат\w*|"
    r"только\s+(?:в\s+)?переписк\w*|"
    r"строго\s+в\s+(?:чат\w*|переписк\w*)|"
    r"исключительно\s+в\s+(?:чат\w*|переписк\w*)"
    r")\b"
)

_COURIER_PATTERNS: Sequence[str] = (
    r"\bкурьер\w*",
    r"\bпеш\w+\s+доставк\w*",
    r"\bтермокороб\w*",
    r"\bтермосумк\w*",
    r"\bразъездн\w+",
    r"\bдоставк\w+\s+заказ\w*",
    r"\bна\s+личн\w+\s+авто",
    r"\bразвоз\w*",
    r"\bпункт\w*\s+выдач\w*",
    r"\bпвз\b",
    r"\bсклад\w*\s+(?:озон|ozon|вайлдберриз|wildberries)",
    r"\bс\s+выездами\b",
    r"\bвыезд\w*\s+на\s+(?:показы|сделки|объекты|встречи|адрес\w*)",
    r"\bвыезж\w+\s+на\s+(?:производств\w*|объект\w*|точк\w*|съемк\w*|съёмк\w*|адрес\w*)",
)

_AVITO_SCAM_PATTERNS: Sequence[str] = (
    r"\bразмещ\w+\s+объявлени\w+\s+на\s+авито",
    r"\bзашел\s+на\s+авито",
    r"\bна\s+карте\s+\+",
    r"\bавито\s+по\s+готов\w+\s+шаблон\w*",
    r"\bпомощник\w*\s+по\s+размещени\w+\s+объявлени\w*",
)

_SCAM_PATTERNS: Sequence[str] = (
    r"\bonlyfans\b",
    r"\bонлифанс\w*",
    r"\bбрачн\w+\s+агентств\w*",
    r"\bот\s+лица\s+модел\w*",
    r"\bсекстинг\w*",
    r"\bкрипто[-\s]?арбитраж\w*",
    r"\bp2p[-\s]?арбитраж\w*",
    r"\bвложени\w+\s+не\s+требу\w*",
    r"\bоплата\s+за\s+отзыв\w*",
    r"\bвыкуп\w*\s+товар\w*",
    r"\bлайк\w*\s+на\s+маркетплейс\w*",
    r"\bсетев\w+\s+маркетинг\w*",
    r"\b(?:oriflame|faberlic|nl\s+international)\b",
)

_CALLS_PATTERNS: Sequence[str] = (
    r"\bисходящ\w+\s+(?:звонк\w*|лини\w*)",
    r"\bвходящ\w+\s+(?:звонк\w*|лини\w*)",
    r"\bприем\w*\s+звонк\w*",
    r"\bобзвон\w*",
    r"\bподтвержден\w*\s+заявок",
    r"\bсозвон\w*\s+с\s+клиент\w*",
    r"\bколл[-\s]?центр\w*",
    r"\bcall[-\s]?центр\w*",
    r"\bcall[-\s]?center\b",
    r"\bip[-\s]?телефони\w*",
    r"\bтелефони\w+",
    r"\bгарнитур\w*",
    r"\bмикрофон\w*",
    r"\bтихое\s+(?:помещение|место)\s+для\s+(?:работы|звонков)",
    r"\bконсультирование\s+по\s+телефону",
    r"\bгоряч\w+\s+лини\w*",
    r"\bвидео[-\s]?аудиосвяз\w*",
    r"\bаудиосвяз\w*",
    r"\bголосов\w+\s+(?:связ\w*|звонк\w*|консульт\w*|поддержк\w*|лини\w*|общен\w*)",
    r"\bтелефонн\w+\s+(?:переговор\w*|продаж\w*|консульт\w*)",
    r"\bконтакт[-\s]?центр\w*",
    r"\bконтактн\w+\s+центр\w*",
    r"\bт[её]пл\w+\s+(?:баз\w*|звонк\w*|лини\w*)",
    r"\bхолодн\w+\s+(?:баз\w*|звонк\w*|обзвон\w*)",
    r"\bисходящ\w+[,\s]+т[её]пл\w+\s+звонк\w*",
    r"\bтелемаркетинг\w*",
    r"\bоператор\w*\s+(?:кц|контакт[-\s]?центра|колл[-\s]?центра)",
)

_HIGH_RISK_DISGUISED_SALES_PATTERNS: Sequence[str] = (
    r"\bбанкротств\w*\s+физ\w*",
    r"\bбанкротств\w*",
    r"\bбфл\b",
    r"\bсписани\w*\s+долг\w*",
    r"\bмфо\b",
    r"\bмикрозайм\w*",
    r"\bподбор\w*\s+недвижимост\w*",
    r"\bдожим\w*\s+заявок",
)

_ONLY_CHAT_MARKER_RE = re.compile(
    r"\b(?:только\s+(?:в\s+)?чат\w*|только\s+(?:в\s+)?переписк\w*|"
    r"строго\s+в\s+(?:чат\w*|переписк\w*)|исключительно\s+в\s+(?:чат\w*|переписк\w*))\b"
)

_SALES_PATTERNS: Sequence[str] = (
    r"\bдопродаж\w*",
    r"\bкросс[-\s]?сейл\w*",
    r"\bcross[-\s]?sell\b",
    r"\bupsell\b",
    r"\bхолодн\w+\s+(?:звонк\w*|баз\w*|продаж\w*)",
    r"\bвыполнени\w+\s+план\w*\s+продаж",
    r"\bтелемаркетинг\w*",
    r"\bоформлени\w+\s+(?:кредитн\w+\s+)?карт",
    r"\bпривлечени\w+\s+клиентов",
    r"\bактивн\w+\s+продаж\w*",
    r"\bтепл\w+\s+продаж\w*",
    r"\bменеджер\w*\s+по\s+продажам\b",
    r"\bsales\s+manager\b",
    r"\bаккаунт[-\s]?менеджер\w*",
    r"\bотдел\w*\s+продаж\w*",
    r"\bс\s+продаж[иа]\b",
    r"%\s*от\s+продаж",
    r"\bпроводить\s+презентаци\w+\s+продукт\w*",
    r"\bвыявлять\s+потребност\w+\s+клиент\w*",
    r"\bобрабатывать\s+входящ\w+\s+заявк\w*",
)

_TITLE_CHAT_RE = re.compile(r"(?:чат|переписк|текст|без\s+звонков|модератор)")
_TITLE_VOICE_PATTERNS: Sequence[str] = (
    r"звонк\w*",
    r"телефон\w*",
    r"колл[-\s]?центр\w*",
    r"call[-\s]?центр\w*",
    r"голос\w*",
    r"call[-\s]?center",
)

_TITLE_SALES_RE = re.compile(
    r"(?:продаж|сейлз|sales|телемаркет|аккаунт|коммерческ|менеджер\s+по\s+работе\s+с\s+клиент)"
)
_TITLE_NON_SALES_ROLE_RE = re.compile(
    r"(?:поддержк|саппорт|support|чат|модератор|ассистент|оператор\s+пк|оператор\s+чат|оператор)"
)

_TITLE_ENTRY_ROLE_RE = re.compile(
    r"(?:поддержк|чат|оператор|модератор|ассистент|без\s+опыта|начинающ)"
)
_TITLE_IT_ROLE_RE = re.compile(
    r"(?:python|backend|frontend|devops|\bqa\b|разработчик|программист|архитектор|\blead\b|\bsenior\b)"
)

_VAGUE_MESSENGER_RE = re.compile(
    r"(?:подробност\w+\s+в\s+(?:телеграм|тг|tg|ватсап|whatsapp)|"
    r"писать\s+в\s+(?:ватсап|whatsapp|л\.?с\.?))"
)

_DIGEST_KEYWORD_RE = re.compile(
    r"(?:подборк\w*\s+(?:вакансий|junior|стаж\w*|удален\w*)|"
    r"пакет\s+вакансий|"
    r"дайджест\s+вакансий|"
    r"#текстодром\b)",
    re.IGNORECASE,
)
_DIGEST_BULLET_LINE_RE = re.compile(
    r"^\s*(?:[•▪▫▸▹🔹🔸✅🔥⭐📌📍🚀💼]|[-–—*]\s+).+"
)


def _detect_digest_reason(title: str, description: str) -> Optional[str]:
    """Detect multi-vacancy digest/roundup posts before LLM."""
    full_norm = _normalize_text(f"{title or ''}\n{description or ''}")
    if _DIGEST_KEYWORD_RE.search(full_norm):
        return "digest_post"

    raw_text = f"{title or ''}\n{description or ''}"
    pipe_bullet_lines = 0
    employer_sep_bullet_lines = 0
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or not _DIGEST_BULLET_LINE_RE.match(stripped):
            continue
        if "|" in stripped:
            pipe_bullet_lines += 1
        if " | " in stripped or " — " in stripped or " - " in stripped:
            employer_sep_bullet_lines += 1
    if pipe_bullet_lines >= 5 or employer_sep_bullet_lines >= 5:
        return "digest_multi_list"
    return None

_LLM_SYSTEM_PROMPT = (
    "Ты эксперт по проверке русскоязычных удалённых вакансий на скрытый развод "
    "(bait-and-switch: обещан чат/удалёнка, но по факту требуются звонки, активные продажи, "
    "курьерская доставка, выезды, офис или скам), а также оценке пригодности для новичков. "
    "Важно: любую роль с голосовой связью, входящими/исходящими звонками, тёплым или холодным "
    "обзвоном, подтверждением заявок по телефону, гарнитурой/IP-телефонией или продажами/дожимом "
    "клиентов обязательно помечай как requires_voice_calls=true / requires_sales=true и "
    "is_bait_and_switch=true (если в заголовке обещан чат или работа без продаж). "
    "Ответь СТРОГО валидным JSON без пояснений вне JSON со следующими полями:\n"
    '{"is_real_remote": bool, "requires_voice_calls": bool, "requires_sales": bool, '
    '"is_courier_or_field": bool, "is_bait_and_switch": bool, "short_reason": "кратко до 80 символов", '
    '"no_experience_ok": bool, "requires_portfolio": bool, '
    '"quality_bonus": int от -20 до 20, "one_line_summary": "суть вакансии в 1 предложение до 180 символов"}'
)


def _normalize_text(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def find_affirmative_matches(
    text: str,
    patterns: Sequence[str],
    window_words: int = 5,
) -> List[str]:
    """Return regex matches that are NOT negated within the preceding clause window."""
    norm = _normalize_text(text)
    if not norm:
        return []

    matches: List[str] = []
    for pattern in patterns:
        for m in re.finditer(pattern, norm):
            left_full = norm[: m.start()]
            # Cut at the nearest clause boundary (., !, ?, ;, \n)
            clause_parts = re.split(r"[.!?;:\n]+", left_full)
            clause_left = clause_parts[-1] if clause_parts else ""
            words = _WORD_RE.findall(clause_left)
            window_text = " ".join(words[-window_words:]) if window_words > 0 else ""
            if window_text and _NEGATION_RE.search(window_text):
                continue
            matches.append(m.group(0))
    return matches


def has_explicit_no_calls_or_sales(text: str) -> bool:
    norm = _normalize_text(text)
    if not norm:
        return False
    return bool(_EXPLICIT_NO_CALLS_OR_SALES_RE.search(norm))


def _check_blocklist(
    vacancy: NormalizedVacancy,
    rules: Sequence[BlocklistRule],
) -> Optional[str]:
    if not rules:
        return None

    emp_id = str(vacancy.employer_id) if vacancy.employer_id is not None else ""
    emp_name = vacancy.employer_name or ""
    full_text = f"{vacancy.title or ''}\n{vacancy.description_clean or ''}"

    for rule in rules:
        if rule.rule_type == "employer_id" and emp_id and rule.pattern == emp_id:
            return "blocklist_employer_id"
        if rule.rule_type == "employer_regex" and emp_name and rule.pattern:
            try:
                if re.search(rule.pattern, emp_name, re.IGNORECASE):
                    return "blocklist_employer_regex"
            except re.error:
                continue
        if rule.rule_type == "text_regex" and rule.pattern:
            try:
                if re.search(rule.pattern, full_text, re.IGNORECASE):
                    return "blocklist_text_regex"
            except re.error:
                continue
    return None


def analyze_vacancy_heuristics(
    vacancy: NormalizedVacancy,
    blocklist_rules: Sequence[BlocklistRule] = (),
    recent_employer_count: int = 0,
    is_duplicate_hash: bool = False,
) -> BaitAnalysis:
    """Synchronous Layer 1 + Layer 2 heuristic anti-bait analyzer."""
    block_reason = _check_blocklist(vacancy, blocklist_rules)
    if block_reason is not None:
        return BaitAnalysis(
            bait_score=100,
            bait_verdict="rejected",
            bait_reasons=[block_reason],
            has_calls=False,
            has_sales=False,
            is_courier_or_field=False,
            llm_checked=False,
        )

    digest_reason = _detect_digest_reason(vacancy.title or "", vacancy.description_clean or "")
    if digest_reason is not None:
        return BaitAnalysis(
            bait_score=100,
            bait_verdict="rejected",
            bait_reasons=[digest_reason],
            has_calls=False,
            has_sales=False,
            is_courier_or_field=False,
            llm_checked=False,
        )

    score = 0
    reasons: List[str] = []
    has_calls = False
    has_sales = False
    is_courier_or_field = False

    # Layer 1: work format
    wf_set = {w.upper() for w in (vacancy.work_format_ids or []) if w}
    if "FIELD_WORK" in wf_set:
        is_courier_or_field = True
        score += 70
        reasons.append("work_format_field")
    if wf_set and ("ON_SITE" in wf_set or "HYBRID" in wf_set) and "REMOTE" not in wf_set:
        score += 60
        reasons.append("not_remote_work_format")

    # Layer 1: mass cloning & duplicate hash
    if recent_employer_count >= 8:
        score += 40
        reasons.append("mass_hiring_clones")
    if is_duplicate_hash:
        score += 35
        reasons.append("duplicate_content_hash")

    # Layer 2: contextual heuristics
    title_norm = _normalize_text(vacancy.title or "")
    body_norm = _normalize_text(vacancy.description_clean or "")
    combined_norm = f"{title_norm}\n{body_norm}"

    # Courier / field work
    if find_affirmative_matches(combined_norm, _COURIER_PATTERNS):
        is_courier_or_field = True
        score += 70
        reasons.append("courier_or_field")

    # Avito ad-posting / scam bait
    if find_affirmative_matches(combined_norm, _AVITO_SCAM_PATTERNS):
        score += 75
        reasons.append("avito_scam_bait")

    # Scam / MLM / webcam chatter
    if find_affirmative_matches(combined_norm, _SCAM_PATTERNS):
        score += 70
        reasons.append("scam_or_mlm_or_webcam")

    # Voice calls detection & title conflict
    if find_affirmative_matches(combined_norm, _CALLS_PATTERNS):
        has_calls = True
        title_promises_chat = bool(_TITLE_CHAT_RE.search(title_norm))
        title_mentions_voice = bool(find_affirmative_matches(title_norm, _TITLE_VOICE_PATTERNS))
        if title_promises_chat and not title_mentions_voice:
            score += 60
            reasons.append("title_chat_body_calls")

    # Sales detection & title conflict
    if find_affirmative_matches(combined_norm, _SALES_PATTERNS):
        has_sales = True
        title_mentions_sales = bool(_TITLE_SALES_RE.search(title_norm))
        title_is_non_sales = bool(_TITLE_NON_SALES_ROLE_RE.search(title_norm))
        if not title_mentions_sales and title_is_non_sales:
            score += 45
            reasons.append("hidden_sales_in_non_sales_role")

    # Salary anomaly bait (non-IT entry role with abnormally high RUB salary)
    is_rub = (vacancy.currency or "RUR").upper() in ("RUR", "RUB")
    is_it_role = bool(_TITLE_IT_ROLE_RE.search(title_norm))
    if (
        is_rub
        and not is_it_role
        and re.search(r"\bбез\s+опыта\b", combined_norm)
        and vacancy.salary_from is not None
        and vacancy.salary_from >= 300_000
    ):
        score += 45
        reasons.append("salary_anomaly_bait")
    elif (
        is_rub
        and _TITLE_ENTRY_ROLE_RE.search(title_norm)
        and not is_it_role
        and (
            (vacancy.salary_to is not None and vacancy.salary_to >= 150_000)
            or (vacancy.salary_from is not None and vacancy.salary_from >= 120_000)
        )
    ):
        score += 30
        reasons.append("salary_anomaly_bait")

    # High-risk niches often disguised as "manager without sales"
    if (
        find_affirmative_matches(combined_norm, _HIGH_RISK_DISGUISED_SALES_PATTERNS)
        and not _ONLY_CHAT_MARKER_RE.search(combined_norm)
    ):
        score += 30
        reasons.append("high_risk_disguised_sales_niche")

    # Vague messenger recruitment
    if len(vacancy.description_clean or "") < 220 and _VAGUE_MESSENGER_RE.search(combined_norm):
        score += 25
        reasons.append("vague_messenger_recruit")

    # Positive bonus for explicit no-calls/no-sales without contradictions
    if (
        has_explicit_no_calls_or_sales(body_norm)
        and not has_calls
        and not has_sales
        and not is_courier_or_field
    ):
        score -= 15

    score = max(0, min(100, score))
    if score >= 60:
        verdict = "rejected"
    elif score >= 25:
        verdict = "suspect"
    else:
        verdict = "clean"

    return BaitAnalysis(
        bait_score=score,
        bait_verdict=verdict,
        bait_reasons=reasons,
        has_calls=has_calls,
        has_sales=has_sales,
        is_courier_or_field=is_courier_or_field,
        llm_checked=False,
    )


def _strip_markdown_json_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _extract_json_object(raw: str) -> Optional[Dict[str, Any]]:
    """Safely extract a JSON dict from LLM content (handles markdown fences and reasoning prose)."""
    if not raw:
        return None
    cleaned = _strip_markdown_json_fence(raw)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    decoder = json.JSONDecoder()
    idx = 0
    while True:
        pos = cleaned.find("{", idx)
        if pos == -1:
            return None
        try:
            obj, _ = decoder.raw_decode(cleaned[pos:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        idx = pos + 1


async def evaluate_gray_zone_with_llm(
    vacancy: NormalizedVacancy,
    client: httpx.AsyncClient,
    api_key: str,
    base_url: str,
    model: str,
    timeout: float = 12.0,
) -> Optional[Dict[str, Any]]:
    """Call OpenAI-compatible chat/completions endpoint for gray-zone arbitration."""
    if not (api_key and base_url and model):
        return None

    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    salary_parts = []
    if vacancy.salary_from is not None:
        salary_parts.append(f"от {vacancy.salary_from}")
    if vacancy.salary_to is not None:
        salary_parts.append(f"до {vacancy.salary_to}")
    salary_str = " ".join(salary_parts) + (f" {vacancy.currency}" if salary_parts else "не указана")

    user_content = (
        f"Заголовок: {vacancy.title or ''}\n"
        f"Работодатель: {vacancy.employer_name or 'не указан'}\n"
        f"Зарплата: {salary_str}\n"
        f"Описание:\n{(vacancy.description_clean or '')[:1500]}"
    )

    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1200,
        "messages": [
            {"role": "system", "content": _LLM_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }

    try:
        resp = await groq_chat_completion_with_retry(
            client=client,
            endpoint=endpoint,
            payload=payload,
            api_key=api_key,
            timeout=timeout,
        )
        if resp.status_code != 200:
            logger.warning(f"[antifraud] LLM HTTP {resp.status_code} for {vacancy.external_id}")
            return None
        await LLM_DAILY_QUOTA.consume_persistent(model=model)
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            logger.warning(f"[antifraud] LLM returned empty choices for {vacancy.external_id}")
            return None
        finish_reason = choices[0].get("finish_reason")
        if finish_reason == "length":
            logger.warning(
                f"[antifraud] LLM response truncated (finish_reason=length) for {vacancy.external_id}"
            )
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        parsed = _extract_json_object(str(content))
        if parsed is None:
            logger.warning(
                f"[antifraud] LLM returned unparseable JSON (finish_reason={finish_reason}) for {vacancy.external_id}"
            )
        return parsed
    except Exception as e:
        logger.warning(f"[antifraud] LLM arbitration failed for {vacancy.external_id}: {e}")
        return None


async def evaluate_vacancy_antifraud(
    vacancy: NormalizedVacancy,
    storage: Optional[VacancyStorage] = None,
    client: Optional[httpx.AsyncClient] = None,
    llm_api_key: str = "",
    llm_base_url: str = "",
    llm_model: str = "",
    use_llm: bool = True,
    *,
    blocklist_rules: Optional[Sequence[BlocklistRule]] = None,
    recent_employer_count: Optional[int] = None,
    is_duplicate_hash: Optional[bool] = None,
    max_llm_calls_per_day: Optional[int] = None,
    allowed_llm_categories: Optional[Sequence[str]] = None,
) -> BaitAnalysis:
    """Full 3-layer anti-bait + quality pipeline; mutates vacancy fields in place and returns BaitAnalysis."""
    from src.vacancies.quality import assess_vacancy_quality

    resolved_rules: Sequence[BlocklistRule] = blocklist_rules if blocklist_rules is not None else []
    resolved_emp_count: int = recent_employer_count if recent_employer_count is not None else 0
    resolved_dup_hash: bool = is_duplicate_hash if is_duplicate_hash is not None else False

    if storage is not None:
        if blocklist_rules is None:
            try:
                resolved_rules = await storage.list_blocklist_rules()
            except Exception as e:
                logger.warning(f"[antifraud] Failed to load blocklist rules: {e}")
        if recent_employer_count is None and vacancy.employer_id:
            try:
                resolved_emp_count = await storage.count_recent_by_employer(vacancy.employer_id)
            except Exception as e:
                logger.warning(f"[antifraud] Failed to count employer vacancies: {e}")
        if is_duplicate_hash is None and vacancy.content_hash:
            try:
                resolved_dup_hash = await storage.exists_content_hash(vacancy.content_hash)
            except Exception as e:
                logger.warning(f"[antifraud] Failed to check content_hash: {e}")

    analysis = analyze_vacancy_heuristics(
        vacancy=vacancy,
        blocklist_rules=resolved_rules,
        recent_employer_count=resolved_emp_count,
        is_duplicate_hash=resolved_dup_hash,
    )

    # Apply heuristic fields before quality assessment
    vacancy.bait_score = analysis.bait_score
    vacancy.bait_verdict = analysis.bait_verdict
    vacancy.bait_reasons = list(analysis.bait_reasons)
    vacancy.has_calls = analysis.has_calls
    vacancy.has_sales = analysis.has_sales
    vacancy.is_courier_or_field = analysis.is_courier_or_field

    quality = assess_vacancy_quality(vacancy)

    daily_limit = (
        int(max_llm_calls_per_day)
        if max_llm_calls_per_day is not None
        else int(settings.LLM_MAX_CALLS_PER_DAY)
    )
    target_categories = (
        frozenset(allowed_llm_categories)
        if allowed_llm_categories is not None
        else TARGET_LLM_CATEGORIES
    )
    has_target_category = bool(set(vacancy.categories or ()) & target_categories)
    passed_basic_filter = (
        not analysis.has_calls
        and not analysis.has_sales
        and not analysis.is_courier_or_field
        and analysis.bait_verdict != "rejected"
    )

    should_call_llm = (
        use_llm
        and client is not None
        and bool(llm_api_key and llm_base_url and llm_model)
        and has_target_category
        and passed_basic_filter
        and (
            analysis.bait_verdict == "suspect"
            or (
                analysis.bait_verdict == "clean"
                and quality.no_experience_ok
                and quality.quality_score >= 45
            )
        )
        and LLM_DAILY_QUOTA.can_consume(daily_limit)
    )

    if should_call_llm:
        llm_res = await evaluate_gray_zone_with_llm(
            vacancy=vacancy,
            client=client,
            api_key=llm_api_key,
            base_url=llm_base_url,
            model=llm_model,
        )
        if llm_res is not None:
            analysis.llm_checked = True
            analysis.has_calls = analysis.has_calls or bool(llm_res.get("requires_voice_calls"))
            analysis.has_sales = analysis.has_sales or bool(llm_res.get("requires_sales"))
            analysis.is_courier_or_field = analysis.is_courier_or_field or bool(
                llm_res.get("is_courier_or_field")
            )
            short_reason = str(llm_res.get("short_reason") or "").strip()
            is_bait = bool(llm_res.get("is_bait_and_switch"))
            is_real_remote = bool(llm_res.get("is_real_remote", True))

            if is_bait or not is_real_remote or analysis.is_courier_or_field:
                analysis.bait_verdict = "rejected"
                analysis.bait_score = max(analysis.bait_score, 75)
                analysis.bait_reasons.append(
                    f"llm:{short_reason}" if short_reason else "llm:rejected"
                )
            else:
                analysis.bait_verdict = "clean"
                analysis.bait_reasons.append(
                    f"llm_ok:{short_reason}" if short_reason else "llm_ok"
                )

            # Optional quality fields from LLM
            if isinstance(llm_res.get("no_experience_ok"), bool):
                quality.no_experience_ok = llm_res["no_experience_ok"]
                if not quality.no_experience_ok and quality.experience_level == "no_exp":
                    quality.experience_level = "unknown"
            if isinstance(llm_res.get("requires_portfolio"), bool):
                quality.requires_portfolio = llm_res["requires_portfolio"]
            bonus_raw = llm_res.get("quality_bonus")
            if isinstance(bonus_raw, (int, float)) and not isinstance(bonus_raw, bool):
                bonus = max(-20, min(20, int(bonus_raw)))
                quality.quality_score = max(0, min(100, quality.quality_score + bonus))
            one_line = str(llm_res.get("one_line_summary") or "").strip()
            if len(one_line) >= 20:
                if len(one_line) > 240:
                    one_line = one_line[:239].rstrip() + "…"
                quality.summary_clean = one_line

    vacancy.bait_score = analysis.bait_score
    vacancy.bait_verdict = analysis.bait_verdict
    vacancy.bait_reasons = list(analysis.bait_reasons)
    vacancy.has_calls = analysis.has_calls
    vacancy.has_sales = analysis.has_sales
    vacancy.is_courier_or_field = analysis.is_courier_or_field
    vacancy.llm_checked = analysis.llm_checked
    vacancy.experience_level = quality.experience_level
    vacancy.no_experience_ok = quality.no_experience_ok
    vacancy.requires_portfolio = quality.requires_portfolio
    vacancy.quality_score = quality.quality_score
    vacancy.quality_highlights = list(quality.quality_highlights)
    vacancy.summary_clean = quality.summary_clean

    return analysis
