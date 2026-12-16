from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from typing import Dict, Optional, Sequence

import httpx

from src.config import settings
from src.vacancies.antifraud import (
    FL_LLM_DAILY_QUOTA,
    _extract_json_object,
    groq_chat_completion_with_retry,
)

logger = logging.getLogger(__name__)

FL_AI_STATS: Dict[str, int] = {
    "checked": 0,
    "llm_calls": 0,
    "junk_filtered": 0,
    "ai_solvable": 0,
}

_FL_LLM_SYSTEM_PROMPT = (
    "Ты практичный аналитик фриланс-заказов для IT-исполнителя, работающего с ИИ-инструментами. "
    "Оцени заказ и верни СТРОГО валидный JSON без пояснений вне JSON:\n"
    '{"is_junk": bool, "ai_solvable": bool, '
    '"ai_verdict": "краткая метка до 50 символов, например: Закрывается с ИИ · скрипт/бот или Нужна ручная работа", '
    '"summary_ru": "2-3 сухих предложения на русском: суть задачи, что нужно на выходе, бюджет/дедлайн; без воды, до 260 символов"}\n'
    "Правила:\n"
    "- НЕ являются мусором (is_junk=false): любой реальный разовый или проектный заказ от клиента "
    "(разработка, скрипты, парсеры, Telegram-боты, автоматизация, интеграции API, ИИ-генерация, "
    "дизайн, карточки маркетплейсов, вёрстка, тексты под задачу), даже если бюджет указан как "
    "«по договорённости», при условии что сформулирована конкретная коммерческая задача.\n"
    "- Отсекай (is_junk=true) явный мусор:\n"
    "  1) верификацию/регистрацию аккаунтов, KYC, микротаски дешевле $10 (или $0.01/слово), отзывы/лайки, казино/серый трафик, спам, поиск бесплатной помощи и оффтоп без задачи;\n"
    "  2) рекламу сервисов, каналов, курсов, вебинаров, банков и бухгалтерии/ИП;\n"
    "  3) штатные full-time вакансии в компании (найм в штат, релокация, поиск сотрудника в команду, а не разового подрядчика);\n"
    "  4) конкурсы, гранты, приём рукописей и объявления без коммерческого заказа от клиента;\n"
    "  5) поиск работы исполнителем (резюме, [FOR HIRE]) или узкопрофильный сложный ручной продакшн в студию.\n"
    "- ai_solvable=true если задачу можно быстро закрыть с помощью нейросети (код, скрипт, бот, парсер, автонаполнение, лендинг, промпты, текст)."
)

_ACCOUNT_VERIFY_PATTERNS: Sequence[str] = (
    r"\bverify\s+(?:my\s+|a\s+|an\s+|this\s+)?(?:google|gmail|apple|aws|azure|cloud|antigravity|phone|sms|id|account)\b",
    r"\bphone\s+verif\w*",
    r"\bsms\s+verif\w*",
    r"\baccount\s+verif\w*",
    r"\bkyc\b",
    r"\bsign\s*up\s+for\s+\$?\d",
    r"\bcreate\s+(?:a\s+)?(?:google|gmail|upwork|fiverr|stripe|paypal)\s+account\b",
    r"\brent\s+(?:your\s+)?(?:upwork|linkedin|freelancer|account)\b",
    r"\bверификац\w*\s+(?:аккаунт|google|гугл|телефон|sms|смс|kyc)",
    r"\bпройти\s+(?:верификац|kyc)\w*",
    r"\bаренд\w*\s+аккаунт\w*",
)

_MICROTASK_PATTERNS: Sequence[str] = (
    r"\b5\s*[-]?\s*min(?:ute)?s?\s+task\b",
    r"\bquick\s+(?:5|10)\s*[-]?\s*min(?:ute)?s?\s+task\b",
    r"\bpaying\s+\$?\s*(?:[1-9]|1[0-4])\b(?!\s*(?:[0-9,.]|[kK]|/h|/hr|\s*per\s+hour))",
    r"\bpay\s+\$?\s*(?:[1-9]|1[0-4])\s*(?:bucks|usd|dollars?)\b",
    r"\b(?:[1-9]|1[0-4])\s+bucks\b",
    r"(?<!\d)\$\s*(?:[1-9]|1[0-4])(?:\.00)?\b(?!\s*(?:[0-9,]|[kK]|/h|/hr|\s*per\s+hour|\s*[-–—]\s*\$?\s*(?:1[5-9]|[2-9]\d|\d{3,})))",
)

_FOR_HIRE_PATTERNS: Sequence[str] = (
    r"\[\s*for\s*[-_]?\s*hire\s*\]",
    r"\[\s*offer\s*\]",
    r"\[\s*forhire\s*\]",
    r"\bavailable\s+for\s+(?:work|hire|freelance)\b",
    r"\bi\s*(?:am|['’]?m)\s+available\s+for\b",
    r"\bhire\s+me\b",
)

_CLIENT_TAG_RE = re.compile(r"\[\s*(?:hiring|task)\s*\]", re.IGNORECASE)

_HARD_AD_INFOBIZ_PATTERNS: Sequence[str] = (
    r"\berid\b",
    r"#реклама\b",
    r"\bоткрыт\w*\s+ип\b",
    r"\bип\s+под\s+ключ\b",
    r"\bналог\w*\s+с\s+доход\w*",
    r"\bбесплатн\w*\s+мастер[-\s]?класс\w*",
    r"\bподпиш(?:ись|итесь)\s+на\s+канал\b",
)

_CONTEXTUAL_AD_INFOBIZ_PATTERNS: Sequence[str] = (
    r"\bвебинар\w*",
    r"\bинтенсив\w*",
    r"\bпромокод\w*",
    r"\bдекларац\w*",
    r"\bналог\w*",
)

_COMMERCIAL_ORDER_MARKER_RE = re.compile(
    r"(?:\bнужен\b|\bнужна\b|\bнужно\b|\bнужны\b|\bищу\b|\bищем\b|"
    r"\bсделать\b|\bразработать\b|\bнастроить\b|\bсверстать\b|"
    r"\bбот\w*|\bлендинг\w*|\bсайт\w*|\bпарсер\w*|\bскрипт\w*|\bкарточк\w*|"
    r"\bбюджет\w*|\bтз\b|\bкворк\w*|\bзаказ\w*|\bпроект\w*)",
    re.IGNORECASE,
)

_FULLTIME_VACANCY_PATTERNS: Sequence[str] = (
    r"#ваканси[яи]\b",
    r"\bв\s+штат\b",
    r"\bfull[\s-]?time\b",
    r"\bполн(?:ая|ой)\s+занятост\w*",
    r"\bоформлени[ея]\s+по\s+тк\b",
    r"\brelocation\b",
    r"\beu/uk/uae\b",
    r"\bapplied\s+ai\s+engineer\b",
)

_SENIOR_TITLE_RE = re.compile(r"\b(?:senior|staff|principal)\b", re.IGNORECASE)
_FREELANCE_ORDER_MARKER_RE = re.compile(
    r"(?:\bбюджет\w*|\bзаказ\w*|\bпроект\w*|\bразов\w*\s+задач\w*|\bсверстать\b|\bсделать\b)",
    re.IGNORECASE,
)

_LITERARY_CONTEST_PATTERNS: Sequence[str] = (
    r"\bрукопис\w*",
    r"\bсинопсис\w*",
    r"\bпри[её]м\s+рукописей\b",
    r"\bиздательство\s+ищет\s+авторов\b",
)

_PII_GEOLOCK_PATTERNS: Sequence[str] = (
    r"\btax\s+return\b",
    r"\bus\s+only\b",
    r"\busa\s+only\b",
    r"\bssn\b",
    r"\bw-?2\b",
    r"\b1099\b",
    r"\bsend\s+us\s+a\s+copy\s+of\b",
    r"\bupload\s+your\b",
    r"\bбесплатн\w*\s+подарк\w*",
    r"\bтестироват\w*\s+ai\s+studio\b",
)


@dataclass
class FreelanceAIResult:
    is_junk: bool
    ai_solvable: bool
    ai_verdict: str
    summary_ru: str
    used_llm: bool
    fallback_reason: str = ""


def _clean_plain_text(raw: str, max_len: int = 240) -> str:
    if not raw:
        return ""
    text = re.sub(r"</?[a-zA-Z][^>]*>", " ", str(raw))
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _is_micro_usd_budget(budget: str) -> bool:
    """Return True if explicit single USD budget is strictly below $15 (excluding hourly rates & k-suffix)."""
    b = (budget or "").strip()
    if not b:
        return False
    low = b.lower()
    if any(tok in low for tok in ("/h", "/hr", "per hour", "hourly", "k")):
        return False
    # Extract all USD amounts in budget string; if max amount < 15, treat as microtask
    amounts: list[float] = []
    for m in re.finditer(r"(?:\$\s*([0-9]+(?:\.[0-9]+)?)|([0-9]+(?:\.[0-9]+)?)\s*(?:\$|usd|bucks))", low):
        num_str = m.group(1) or m.group(2)
        if num_str:
            try:
                amounts.append(float(num_str))
            except ValueError:
                pass
    if amounts and max(amounts) < 15.0:
        return True
    return False


def _is_low_rub_budget(budget: str, min_rub: Optional[int] = None) -> bool:
    """Return True if explicit RUB budget is strictly below FL_MIN_BUDGET_RUB (ignoring hourly & negotiable)."""
    threshold = int(
        min_rub if min_rub is not None else getattr(settings, "FL_MIN_BUDGET_RUB", 1500)
    )
    if threshold <= 0:
        return False
    b = (budget or "").strip()
    if not b:
        return False
    low = b.lower().replace("\u00a0", " ").replace("\u202f", " ")
    if any(tok in low for tok in ("договор", "/час", "/ч", "в час", "per hour", "hourly", "$", "usd", "€", "eur")):
        return False
    amounts: list[int] = []
    for m in re.finditer(
        r"(?<!\d)(\d{1,3}(?:\s?\d{3})+|\d+)(?:\s*(?:к|k|тыс\.?))?\s*(?:₽|руб(?:\.|лей|ля)?|р\b)",
        low,
    ):
        raw_num = m.group(1).replace(" ", "")
        matched_span = m.group(0)
        try:
            val = int(raw_num)
        except ValueError:
            continue
        if re.search(r"(?:к|k|тыс)", matched_span):
            val *= 1000
        if val > 0:
            amounts.append(val)
    if amounts and max(amounts) < threshold:
        return True
    return False


def is_obvious_fl_junk(title: str, body: str, budget: str = "") -> bool:
    """Deterministic zero-cost pre-filter blocking [FOR HIRE], ads, full-time jobs, contests, KYC, PII/geolock, low RUB, and <$15 microtasks."""
    title_str = title or ""
    if not _CLIENT_TAG_RE.search(title_str):
        for_hire_target = f"{title_str}\n{(body or '')[:400]}"
        for pat in _FOR_HIRE_PATTERNS:
            if re.search(pat, for_hire_target, re.IGNORECASE):
                return True
    combined = f"{title_str}\n{body or ''}\n{budget or ''}".lower()
    for pat in (
        *_ACCOUNT_VERIFY_PATTERNS,
        *_MICROTASK_PATTERNS,
        *_HARD_AD_INFOBIZ_PATTERNS,
        *_FULLTIME_VACANCY_PATTERNS,
        *_LITERARY_CONTEST_PATTERNS,
        *_PII_GEOLOCK_PATTERNS,
    ):
        if re.search(pat, combined, re.IGNORECASE):
            return True
    if not _COMMERCIAL_ORDER_MARKER_RE.search(combined):
        for pat in _CONTEXTUAL_AD_INFOBIZ_PATTERNS:
            if re.search(pat, combined, re.IGNORECASE):
                return True
    if _SENIOR_TITLE_RE.search(title_str) and not _FREELANCE_ORDER_MARKER_RE.search(combined):
        return True
    if _is_micro_usd_budget(budget):
        return True
    if _is_low_rub_budget(budget):
        return True
    return False


def _truncate(text: str, max_len: int) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def _fallback_result(title: str, body: str, reason: str = "fallback") -> FreelanceAIResult:
    summary = _clean_plain_text(body, max_len=240) or _clean_plain_text(title, max_len=240)
    return FreelanceAIResult(
        is_junk=False,
        ai_solvable=False,
        ai_verdict="Ручная оценка",
        summary_ru=summary,
        used_llm=False,
        fallback_reason=reason,
    )


async def analyze_freelance_lead(
    title: str,
    body: str,
    source: str,
    budget: str,
    client: Optional[httpx.AsyncClient] = None,
) -> FreelanceAIResult:
    """Analyze a freelance order via deterministic junk filter + Groq LLM with graceful fallback."""
    FL_AI_STATS["checked"] += 1

    if is_obvious_fl_junk(title, body, budget):
        FL_AI_STATS["junk_filtered"] += 1
        return FreelanceAIResult(
            is_junk=True,
            ai_solvable=False,
            ai_verdict="Отсеяно пре-фильтром",
            summary_ru="",
            used_llm=False,
        )

    api_key = (settings.LLM_API_KEY or "").strip()
    base_url = (settings.LLM_BASE_URL or "").strip()
    model = (getattr(settings, "FL_LLM_MODEL", "") or "").strip() or "openai/gpt-oss-20b"
    daily_limit = int(getattr(settings, "LLM_MAX_CALLS_PER_DAY", 95))

    if not (api_key and base_url and model):
        return _fallback_result(title, body, reason="llm_unconfigured")
    if not FL_LLM_DAILY_QUOTA.can_consume(daily_limit):
        return _fallback_result(title, body, reason="quota_exhausted")

    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    user_content = (
        f"Источник: {source or 'freelance'}\n"
        f"Заголовок: {_clean_plain_text(title, max_len=240)}\n"
        f"Бюджет: {_clean_plain_text(budget, max_len=100) or 'не указан'}\n"
        f"Описание:\n{_clean_plain_text(body, max_len=1500)}"
    )
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1200,
        "messages": [
            {"role": "system", "content": _FL_LLM_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=15.0)
    try:
        resp = await groq_chat_completion_with_retry(
            client=http_client,
            endpoint=endpoint,
            payload=payload,
            api_key=api_key,
            timeout=15.0,
        )
        if resp.status_code != 200:
            logger.warning(f"[fl_ai] LLM HTTP {resp.status_code} for lead '{(title or '')[:60]}'")
            return _fallback_result(title, body, reason=f"http_{resp.status_code}")

        # Consume daily quota strictly after HTTP 200
        await FL_LLM_DAILY_QUOTA.consume_persistent(model=model)
        FL_AI_STATS["llm_calls"] += 1

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return _fallback_result(title, body, reason="empty_choices")

        content = (choices[0].get("message") or {}).get("content") or ""
        parsed = _extract_json_object(str(content))
        if not parsed:
            logger.warning(f"[fl_ai] Unparseable JSON from LLM for lead '{(title or '')[:60]}'")
            return _fallback_result(title, body, reason="invalid_json")

        is_junk = bool(parsed.get("is_junk", False))
        ai_solvable = bool(parsed.get("ai_solvable", False))
        default_verdict = "Закрывается с ИИ" if ai_solvable else "Нужна ручная работа"
        ai_verdict = _truncate(str(parsed.get("ai_verdict") or default_verdict), 50) or default_verdict
        raw_summary = str(parsed.get("summary_ru") or "").strip()
        summary_ru = _truncate(raw_summary, 260) if raw_summary else _clean_plain_text(body or title, max_len=240)

        if is_junk:
            FL_AI_STATS["junk_filtered"] += 1
        elif ai_solvable:
            FL_AI_STATS["ai_solvable"] += 1

        return FreelanceAIResult(
            is_junk=is_junk,
            ai_solvable=ai_solvable,
            ai_verdict=ai_verdict,
            summary_ru=summary_ru,
            used_llm=True,
        )
    except Exception as exc:
        logger.warning(f"[fl_ai] LLM analysis failed: {exc}")
        return _fallback_result(title, body, reason="exception")
    finally:
        if owns_client:
            await http_client.aclose()
