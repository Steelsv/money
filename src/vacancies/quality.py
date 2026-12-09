from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import List, Optional, Sequence, Tuple

from src.vacancies.antifraud import find_affirmative_matches, has_explicit_no_calls_or_sales
from src.vacancies.models import NormalizedVacancy


@dataclass
class QualityAssessment:
    experience_level: str = "unknown"  # "no_exp" | "junior" | "middle_plus" | "unknown"
    no_experience_ok: bool = False
    requires_portfolio: bool = False
    quality_score: int = 0
    quality_highlights: List[str] = field(default_factory=list)
    summary_clean: str = ""


_PORTFOLIO_PATTERNS: Sequence[str] = (
    r"\bпортфолио\b",
    r"\bссылк\w+\s+на\s+работ\w*",
    r"\bпример\w+\s+работ\w*",
    r"\bbehance\b",
    r"\bdribbble\b",
    r"\bgithub\s+обязател\w*",
    r"\bприкрепи\w*\s+(?:кейс\w*|портфолио|работ\w*)",
    r"\bналичи\w+\s+(?:портфолио|кейс\w*)",
)

_EXPLICIT_NO_PORTFOLIO_RE = re.compile(
    r"\b(?:без\s+портфолио|портфолио\s+не\s+(?:нужн\w*|требует\w*|обязательн\w*))\b",
    re.IGNORECASE,
)

_TRAILING_NEGATION_RE = re.compile(
    r"^\s*(?:работы\s+)?не\s+(?:требует\w*|нужн\w*|нужен|обязател\w*|важн\w*|важен)\b",
    re.IGNORECASE,
)

_MIDDLE_PLUS_PATTERNS: Sequence[str] = (
    r"\b(?:middle|senior|lead|staff|principal|architect|head\s+of|тимлид\w*|руководител\w*|директор\w*|архитектор\w*|старш\w+|ведущ\w+)\b",
    r"\bопыт\w*\s+(?:работы\s+)?от\s+[1-9]",
    r"\bот\s+[1-9]\s*(?:год|года|лет)\s+опыта\b",
    r"\bкоммерческ\w+\s+опыт\w*",
    r"\bопыт\w*\s+в\s+аналогичной\s+должности\s+обязател\w*",
)

_NO_EXP_PATTERNS: Sequence[str] = (
    r"\bбез\s+опыта\b",
    r"\bможно\s+без\s+опыта\b",
    r"\bрассмотрим\s+без\s+опыта\b",
    r"\bопыт\w*\s+(?:работы\s+)?не\s+(?:требуется|нужен|важен|обязателен)\b",
    r"\bобучим\s+с\s+нуля\b",
    r"\bобучение\s+с\s+нуля\b",
    r"\bоплачиваем\w+\s+обучени\w*",
    r"\bнаучим\s+всему\b",
    r"\bначинающ\w+\s+специалист\w*",
    r"\bстажировк\w*",
)

_JUNIOR_PATTERNS: Sequence[str] = (
    r"\bjunior\b",
    r"\bстажер\w*",
    r"\bмладш\w+\s+специалист\w*",
)

_TRAINING_RE = re.compile(
    r"\b(?:оплачиваем\w+\s+обучени\w*|обучение\s+с\s+нуля|наставник\w*|ментор\w*|обучим)\b",
    re.IGNORECASE,
)
_OFFICIAL_FIX_RE = re.compile(
    r"\b(?:тк\s+рф|официальн\w+\s+оформлени\w*|белая\s+зп|фиксированн\w+\s+(?:оклад\w*|оплат\w*)|оклад\s*\+)\b",
    re.IGNORECASE,
)
_SCHEDULE_RE = re.compile(
    r"(?:\b(?:5/2|2/2|4/3)\b|\b(?:сменн\w+\s+график\w*|гибк\w+\s+график\w*|частичн\w+\s+занятост\w*)\b)",
    re.IGNORECASE,
)
_PERCENT_ONLY_RE = re.compile(
    r"(?:только\s*%|без\s+оклада|оплата\s+за\s+сделку)",
    re.IGNORECASE,
)

# Summary cleanup patterns
_INVISIBLE_CHARS_RE = re.compile(r"[\u2800\u200b\u200c\u200d\ufeff\xa0\u202f]")
_HABR_INTRO_RE = re.compile(
    r"Компания\s+[«\"'][^»\"']+[»\"']\s+ищет\s+хорошего\s+специалиста\s+на\s+вакансию\s+[«\"'][^»\"']+[»\"']\.?\s*",
    re.IGNORECASE,
)
_HABR_META_RE = re.compile(
    r"(?:(?:[А-ЯЁ][а-яё-]+(?:\s+[А-ЯЁ][а-яё-]+)?\.\s+)?(?:Полный|Неполный)\s+рабочий\s+день\.\s*(?:Можно\s+удалённо\.?|Можно\s+удаленно\.?)?|"
    r"(?:Можно\s+удалённо|Можно\s+удаленно)\.?\s*)",
    re.IGNORECASE,
)
_EMPTY_SKILLS_TAIL_RE = re.compile(
    r"(?:^|\s)(?:Требуемые\s+)?[Нн]авыки\s*:\s*[.,;\s]*(?=$|\n)",
    re.IGNORECASE,
)
_HABR_SKILLS_BLOCK_RE = re.compile(
    r"(?:Требуемые\s+навыки|Навыки)\s*:\s*([^\n]+)",
    re.IGNORECASE,
)
_HABR_LEADING_SALARY_RE = re.compile(
    r"^\s*(?:от|до)\s+\d[\d\s]*(?:₽|руб(?:\.|лей|ля)?|\$|usd|€|eur)?"
    r"(?:\s*(?:до|[-–—])\s*\d[\d\s]*)?\s*(?:₽|руб(?:\.|лей|ля)?|\$|usd|€|eur)\.?\s*",
    re.IGNORECASE,
)
_LEADING_CITY_COUNTRY_RE = re.compile(
    r"^\s*[А-ЯЁA-Z][а-яёa-z-]+(?:\s+[А-ЯЁA-Z][а-яёa-z-]+)?\s*\((?:Россия|РФ|Беларусь|Казахстан|Удалённо|Удаленно)[^)]*\)\.?\s*",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"(?:https?://\S+|www\.\S+|t\.me/\S+)", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"(?:^|\s)#[a-zA-Zа-яА-ЯёЁ0-9_]+")
_EMOJI_RUN_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]{1,}"
)
_DUTIES_PRIORITY_RE = re.compile(
    r"(?:обязанност|задачи|что\s+делать|чем\s+предстоит|условия|мы\s+предлагаем|график|оклад|обучение|оформление)",
    re.IGNORECASE,
)
_SALARY_ONLY_LINE_RE = re.compile(
    r"^[\s\d\s₽рубkк.,\-–—отдозп/:/]+$",
    re.IGNORECASE,
)

_TG_BEGINNER_CHANNELS = frozenset({"noexperience", "nanyatassistenta"})
_TG_SOFT_SALARY_CATEGORIES = frozenset({"support_chat", "moderator", "assistant"})
_TG_URL_CHANNEL_RE = re.compile(r"(?:^|://)t\.me/(?:s/)?([a-zA-Z0-9_]+)", re.IGNORECASE)


def _extract_tg_channel(vacancy: NormalizedVacancy) -> str:
    emp = (vacancy.employer_name or "").strip()
    if emp.startswith("@") and len(emp) > 1:
        return emp.lstrip("@").strip().lower()
    ext = (vacancy.external_id or "").strip()
    if "/" in ext:
        return ext.split("/", 1)[0].lstrip("@").strip().lower()
    match = _TG_URL_CHANNEL_RE.search(vacancy.url or "")
    if match:
        return match.group(1).strip().lower()
    return ""


def _norm(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def _find_affirmative_bidirectional(text: str, patterns: Sequence[str]) -> List[str]:
    """Check affirmative matches with both left negation (find_affirmative_matches) and trailing negation."""
    norm = _norm(text)
    if not norm:
        return []
    # First check via standard left-negation filter
    if not find_affirmative_matches(norm, patterns):
        return []
    result: List[str] = []
    for pat in patterns:
        for m in re.finditer(pat, norm):
            # Verify left negation for this exact match snippet
            if not find_affirmative_matches(norm[: m.end()], (pat,)):
                continue
            # Check trailing negation immediately after match ("коммерческий опыт не требуется")
            right_tail = norm[m.end() : m.end() + 40]
            if _TRAILING_NEGATION_RE.match(right_tail):
                continue
            result.append(m.group(0))
    return result


def assess_experience_and_portfolio(
    title: str,
    description_clean: str,
) -> Tuple[str, bool, bool, bool]:
    """Return (experience_level, no_experience_ok, requires_portfolio, explicit_no_portfolio)."""
    combined = f"{title or ''}\n{description_clean or ''}"
    combined_norm = _norm(combined)

    explicit_no_portfolio = bool(_EXPLICIT_NO_PORTFOLIO_RE.search(combined_norm))
    if explicit_no_portfolio:
        requires_portfolio = False
    else:
        requires_portfolio = bool(_find_affirmative_bidirectional(combined_norm, _PORTFOLIO_PATTERNS))

    # Middle+ check (bidirectional negation so "коммерческий опыт не требуется" won't trigger)
    has_middle_plus = bool(_find_affirmative_bidirectional(combined_norm, _MIDDLE_PLUS_PATTERNS))
    if has_middle_plus:
        return "middle_plus", False, requires_portfolio, explicit_no_portfolio

    # No-experience check
    has_no_exp = any(re.search(pat, combined_norm) for pat in _NO_EXP_PATTERNS)
    if has_no_exp:
        return "no_exp", True, requires_portfolio, explicit_no_portfolio

    # Junior check
    has_junior = any(re.search(pat, combined_norm) for pat in _JUNIOR_PATTERNS)
    if has_junior:
        return "junior", False, requires_portfolio, explicit_no_portfolio

    return "unknown", False, requires_portfolio, explicit_no_portfolio


def _truncate_word_boundary(text: str, max_len: int = 240) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 1]
    last_space = cut.rfind(" ")
    if last_space >= max_len // 2:
        cut = cut[:last_space]
    return cut.rstrip(" ,;:-–—") + "…"


def normalize_habr_skills_block(text: str) -> str:
    """Convert 'Требуемые навыки: #React.js, #1C:ERP, #CI/CD' into clean 'Навыки: React.js, 1C:ERP, CI/CD'."""
    if not text:
        return ""

    def _replace_skills(match: re.Match[str]) -> str:
        tail = match.group(1) or ""
        # Stop at sentence boundary if followed by regular prose (e.g. ". Обязанности:")
        prose_split = re.split(r"(?<=\S)\.\s+(?=[А-ЯЁA-Z])", tail, maxsplit=1)
        skills_part = prose_split[0]
        trailing_prose = f". {prose_split[1]}" if len(prose_split) > 1 else ""

        cleaned_tokens: List[str] = []
        seen = set()
        for raw_tok in re.split(r"[,;]+", skills_part):
            tok = re.sub(r"(?:^|\s)#+", " ", raw_tok).strip(" .,:;-–—\t")
            tok = re.sub(r"\s+", " ", tok).strip()
            if not tok or not re.search(r"[0-9a-zA-Zа-яА-ЯёЁ]", tok):
                continue
            key = tok.lower()
            if key not in seen:
                seen.add(key)
                cleaned_tokens.append(tok)

        if not cleaned_tokens:
            return trailing_prose.lstrip(". ").strip()
        return f"Навыки: {', '.join(cleaned_tokens)}{trailing_prose}"

    return _HABR_SKILLS_BLOCK_RE.sub(_replace_skills, text)


def _strip_leading_habr_salary(text: str) -> str:
    """Strip duplicated leading salary sentence such as 'От 40 000 ₽ до 55 000 ₽.'."""
    if not text:
        return ""
    prev = None
    cur = text
    while prev != cur:
        prev = cur
        cur = _HABR_LEADING_SALARY_RE.sub("", cur).lstrip()
    return cur


def clean_full_description(description_clean: str, max_len: int = 1800) -> str:
    """Clean description for expanded DM card: strip invisible chars & Habr noise, keep readable paragraphs."""
    raw = _INVISIBLE_CHARS_RE.sub(" ", description_clean or "").strip()
    if not raw:
        return ""
    raw = _HABR_INTRO_RE.sub("", raw)
    raw = _strip_leading_habr_salary(raw)
    raw = _HABR_META_RE.sub("", raw)
    raw = _LEADING_CITY_COUNTRY_RE.sub("", raw)
    raw = _strip_leading_habr_salary(raw)
    raw = normalize_habr_skills_block(raw)
    raw = _EMPTY_SKILLS_TAIL_RE.sub("", raw)

    cleaned_lines: List[str] = []
    for line in raw.splitlines():
        line_clean = re.sub(r"[ \t]+", " ", line).strip()
        if not line_clean:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        line_clean = _LEADING_CITY_COUNTRY_RE.sub("", line_clean).strip()
        line_clean = _strip_leading_habr_salary(line_clean)
        line_clean = normalize_habr_skills_block(line_clean)
        line_clean = _EMPTY_SKILLS_TAIL_RE.sub("", line_clean).strip()
        if line_clean:
            cleaned_lines.append(line_clean)

    joined = "\n".join(cleaned_lines).strip()
    if len(joined) <= max_len:
        return joined
    cut = joined[: max_len - 1]
    last_space = max(cut.rfind(" "), cut.rfind("\n"))
    if last_space >= max_len // 2:
        cut = cut[:last_space]
    return cut.rstrip(" ,;:-–—\n") + "…"


def build_clean_summary(
    title: str,
    description_clean: str,
    employer_name: Optional[str] = None,
    max_len: int = 240,
) -> str:
    """Build a concise, clean, human-readable summary (<= 240 chars) without RSS/TG noise."""
    raw = _INVISIBLE_CHARS_RE.sub(" ", description_clean or "").strip()
    if not raw:
        return ""

    # Strip Habr Career RSS boilerplate, duplicated leading salary, & normalize skills BEFORE stripping hashtags
    raw = _HABR_INTRO_RE.sub("", raw)
    raw = _strip_leading_habr_salary(raw)
    raw = _HABR_META_RE.sub("", raw)
    raw = _LEADING_CITY_COUNTRY_RE.sub("", raw)
    raw = _strip_leading_habr_salary(raw)
    raw = normalize_habr_skills_block(raw)
    raw = _EMPTY_SKILLS_TAIL_RE.sub("", raw)
    # Strip raw URLs and remaining TG hashtag clouds
    raw = _URL_RE.sub(" ", raw)
    raw = _HASHTAG_RE.sub(" ", raw)
    # Strip decorative emojis
    raw = _EMOJI_RUN_RE.sub(" ", raw)

    title_norm = re.sub(r"[^0-9a-zа-я]+", " ", _norm(title or "")).strip()
    emp_norm = re.sub(r"[^0-9a-zа-я]+", " ", _norm(employer_name or "")).strip()

    lines: List[str] = []
    for idx, line in enumerate(raw.splitlines()):
        cleaned = re.sub(r"[ \t]+", " ", line).strip(" •·|-–—\t")
        if not cleaned or len(cleaned) < 4:
            continue
        if _SALARY_ONLY_LINE_RE.match(cleaned):
            continue
        if idx == 0:
            line_norm = re.sub(r"[^0-9a-zа-я]+", " ", _norm(cleaned)).strip()
            if title_norm and (line_norm == title_norm or line_norm.startswith(title_norm)):
                # Drop leading duplicate of title (often "Title — 50 000 ₽")
                rest = line_norm[len(title_norm) :].strip()
                if not rest or len(rest) < 25:
                    continue
            if emp_norm and line_norm == emp_norm:
                continue
        lines.append(cleaned)

    if not lines:
        return _truncate_word_boundary(raw, max_len=max_len)

    # Split into sentence-like segments
    segments: List[str] = []
    for line in lines:
        parts = re.split(r"(?<=[.!?])\s+", line)
        for p in parts:
            p = p.strip()
            if len(p) >= 8:
                segments.append(p)

    if not segments:
        segments = lines

    # Prefer informative sentences (duties / conditions) while keeping order
    prioritized = [s for s in segments if _DUTIES_PRIORITY_RE.search(s)]
    if prioritized:
        selected: List[str] = []
        seen = set()
        for s in prioritized[:3]:
            if s not in seen:
                seen.add(s)
                selected.append(s)
        if len(" ".join(selected)) < 120:
            for s in segments:
                if s not in seen:
                    seen.add(s)
                    selected.append(s)
                    if len(selected) >= 3 or len(" ".join(selected)) >= 180:
                        break
        candidate = " ".join(selected)
    else:
        candidate = " ".join(segments[:3])

    return _truncate_word_boundary(candidate, max_len=max_len)


def assess_vacancy_quality(vacancy: NormalizedVacancy) -> QualityAssessment:
    """Compute experience/portfolio flags, 0..100 quality_score, highlights, and clean summary."""
    exp_level, no_exp_ok, req_portfolio, explicit_no_portfolio = assess_experience_and_portfolio(
        vacancy.title or "",
        vacancy.description_clean or "",
    )

    is_tg = (vacancy.source or "").lower() == "tg"
    if is_tg and exp_level == "unknown" and _extract_tg_channel(vacancy) in _TG_BEGINNER_CHANNELS:
        exp_level = "no_exp"
        no_exp_ok = True

    combined = f"{vacancy.title or ''}\n{vacancy.description_clean or ''}"
    combined_norm = _norm(combined)

    score = 30
    highlights: List[str] = []

    def _add_hl(label: str) -> None:
        if label not in highlights:
            highlights.append(label)

    if no_exp_ok and not req_portfolio:
        _add_hl("без опыта")
    if explicit_no_portfolio:
        _add_hl("без портфолио")

    # Positive signals
    if _TRAINING_RE.search(combined_norm):
        score += 20
        _add_hl("обучение с нуля")

    if _OFFICIAL_FIX_RE.search(combined_norm):
        score += 20
        _add_hl("фикс / официальное")

    if _SCHEDULE_RE.search(combined_norm):
        score += 10
        _add_hl("понятный график")

    # Salary check (convert USD/EUR to RUB equivalent for scoring)
    _currency_rates = {"RUR": 1.0, "RUB": 1.0, "USD": 90.0, "EUR": 98.0}
    has_salary = vacancy.salary_from is not None or vacancy.salary_to is not None
    cur_code = (vacancy.currency or "RUR").upper()
    rate = _currency_rates.get(cur_code)
    has_salary_anomaly = "salary_anomaly_bait" in (vacancy.bait_reasons or [])
    has_soft_salary_cat = bool(
        _TG_SOFT_SALARY_CATEGORIES & set(vacancy.categories or ())
    )
    if has_salary:
        if rate is not None and not has_salary_anomaly:
            effective_sal = max(
                v for v in (vacancy.salary_from, vacancy.salary_to) if v is not None
            )
            effective_sal_rub = int(effective_sal * rate)
            if effective_sal_rub >= 30_000:
                if no_exp_ok and effective_sal_rub >= 50_000:
                    score += 20
                    _add_hl("достойная ЗП")
                else:
                    score += 15
    elif not (is_tg and (has_soft_salary_cat or (no_exp_ok and vacancy.bait_score == 0))):
        score -= 10

    # Confirmed remote
    wf_set = {w.upper() for w in (vacancy.work_format_ids or []) if w}
    if "REMOTE" in wf_set:
        score += 10
    else:
        score -= 25

    # Soft boost for clean, detailed remote TG vacancies in target text roles without explicit salary
    desc_len = len((vacancy.description_clean or "").strip())
    if (
        is_tg
        and not has_salary
        and has_soft_salary_cat
        and "REMOTE" in wf_set
        and desc_len >= 160
        and vacancy.bait_score == 0
    ):
        score += 5

    # Explicit no calls/sales
    if has_explicit_no_calls_or_sales(combined_norm) and not vacancy.has_calls:
        score += 10
        _add_hl("без звонков")

    # Direct employer (not just @channel)
    emp = (vacancy.employer_name or "").strip()
    if emp and not emp.startswith("@") and emp.lower() not in ("не указан", "работодатель не указан"):
        score += 10

    # Penalties (short TG posts without bait use a softer threshold so concise no-exp remote posts stay >= 35)
    if desc_len < 160:
        if is_tg and no_exp_ok and "REMOTE" in wf_set and vacancy.bait_score == 0 and desc_len >= 80:
            score -= 5
        else:
            score -= 15

    if _PERCENT_ONLY_RE.search(combined_norm):
        score -= 30

    if vacancy.bait_score > 0:
        score -= vacancy.bait_score // 2

    final_score = max(0, min(100, score))
    summary = build_clean_summary(
        vacancy.title or "",
        vacancy.description_clean or "",
        vacancy.employer_name,
    )

    return QualityAssessment(
        experience_level=exp_level,
        no_experience_ok=no_exp_ok,
        requires_portfolio=req_portfolio,
        quality_score=final_score,
        quality_highlights=highlights[:4],
        summary_clean=summary,
    )
