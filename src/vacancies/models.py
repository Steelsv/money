from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import re
from typing import List, Optional, Tuple

MIN_VALID_SALARY_RUB = 10_000
MAX_VALID_SALARY_RUB = 1_500_000
MIN_VALID_SALARY_FX = 200
MAX_VALID_SALARY_FX = 30_000

_LEADING_EMOJI_NOISE_RE = re.compile(
    r"^[\s\u2800\u200b\u200c\u200d\ufeff\xa0\u202f"
    r"\U0001F000-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2B00-\u2BFF\u2190-\u21FF"
    r"\u25A0-\u25FF\uFE0E\uFE0F\u20E3•·●○◦▪▫\-–—|/:!]+",
    re.UNICODE,
)


def strip_leading_emojis(text: str) -> str:
    """Remove leading decorative emojis, symbols, and bullets from a vacancy title."""
    if not text:
        return ""
    cleaned = _LEADING_EMOJI_NOISE_RE.sub("", text).strip()
    return cleaned or text.strip()


@dataclass
class NormalizedVacancy:
    source: str  # "hh" | "tg"
    external_id: str
    content_hash: str
    title: str
    employer_id: Optional[str] = None
    employer_name: Optional[str] = None
    salary_from: Optional[int] = None
    salary_to: Optional[int] = None
    currency: str = "RUR"
    city_or_region: Optional[str] = None
    url: str = ""
    description_clean: str = ""
    work_format_ids: List[str] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    published_at: Optional[datetime] = None
    has_calls: bool = False
    has_sales: bool = False
    is_courier_or_field: bool = False
    bait_score: int = 0
    bait_verdict: str = "raw"
    bait_reasons: List[str] = field(default_factory=list)
    llm_checked: bool = False
    experience_level: str = "unknown"  # "no_exp" | "junior" | "middle_plus" | "unknown"
    no_experience_ok: bool = False
    requires_portfolio: bool = False
    quality_score: int = 0
    quality_highlights: List[str] = field(default_factory=list)
    summary_clean: str = ""


def _normalize_hash_part(text: Optional[str]) -> str:
    if not text:
        return ""
    lowered = text.lower().replace("ё", "е")
    cleaned = re.sub(r"[^0-9a-zа-я\s]", " ", lowered)
    return re.sub(r"\s+", " ", cleaned).strip()


_GEO_OR_FORMAT_TOKEN = (
    r"москва|санкт[-\s]?петербург|спб|екатеринбург|казань|новосибирск|пермь|"
    r"нижний\s+новгород|самара|ростов[-\s]?на[-\s]?дону|краснодар|воронеж|уфа|"
    r"челябинск|омск|красноярск|волгоград|тюмень|саратов|иркутск|владивосток|"
    r"калининград|сочи|минск|астана|алматы|рф|россия|рб|беларусь|казахстан|"
    r"снг|удалённо|удаленно|удаленка|удалёнка|remote|гибрид|офис|вся\s+россия"
)
_TRAILING_GEO_PARENS_RE = re.compile(
    rf"\s*\(\s*(?:{_GEO_OR_FORMAT_TOKEN})(?:\s*[,/|]\s*(?:{_GEO_OR_FORMAT_TOKEN}))*\s*\)\s*$",
    re.IGNORECASE,
)


def compute_vacancy_content_hash(
    employer_name: Optional[str],
    title: str,
    description_clean: str,
) -> str:
    """Compute deterministic sha256 hash for vacancy deduplication across sources."""
    emp = _normalize_hash_part(employer_name)
    title_no_geo = _TRAILING_GEO_PARENS_RE.sub("", title or "").strip()
    norm_title = _normalize_hash_part(title_no_geo)
    desc300 = _normalize_hash_part(description_clean)[:300]
    payload = f"{emp}|{norm_title}|{desc300}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_amount(num_str: str, unit_str: Optional[str]) -> Optional[int]:
    digits = re.sub(r"\s+", "", num_str)
    if not digits.isdigit():
        return None
    val = int(digits)
    unit = (unit_str or "").lower().strip()
    if unit.startswith(("к", "k", "тыс")):
        val *= 1000
    if MIN_VALID_SALARY_RUB <= val <= MAX_VALID_SALARY_RUB:
        return val
    return None


def _is_thousand_unit(unit_str: Optional[str]) -> bool:
    unit = (unit_str or "").lower().strip()
    return unit.startswith(("к", "k", "тыс"))


_NUM_TOKEN = r"(\d{1,3}(?:[ \t]\d{3})+|\d{2,7})"
_THOUSAND_UNIT = r"(?:к|k|тыс\.?)"
_RUB_UNIT = r"(?:₽|руб(?:\.|лей|ля)?|р\.?(?:\s*/\s*мес)?)"
_ANY_UNIT = rf"(?:{_THOUSAND_UNIT}(?:\s*{_RUB_UNIT})?|{_RUB_UNIT})"

_SALARY_RANGE_RE = re.compile(
    rf"(?:^|(?<=[^\w]))(?:от\s+)?{_NUM_TOKEN}\s*({_THOUSAND_UNIT})?\s*(?:[-–—]|до)\s*{_NUM_TOKEN}\s*({_ANY_UNIT})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)
_SALARY_FROM_RE = re.compile(
    rf"(?:^|(?<=[^\w]))от\s+{_NUM_TOKEN}\s*({_ANY_UNIT})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)
_SALARY_TO_RE = re.compile(
    rf"(?:^|(?<=[^\w]))до\s+{_NUM_TOKEN}\s*({_ANY_UNIT})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)
_SALARY_SINGLE_RE = re.compile(
    rf"(?:^|(?<=[^\w]))(?:(?:зп|з/п|зарплата|оклад|доход|ставка)\s*[:\-–—]?\s*)?{_NUM_TOKEN}\s*({_ANY_UNIT})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)


def _parse_fx_amount(num_str: str, unit_str: Optional[str]) -> Optional[int]:
    digits = re.sub(r"\s+", "", num_str)
    if not digits.isdigit():
        return None
    val = int(digits)
    unit = (unit_str or "").lower().strip()
    if unit.startswith(("к", "k")):
        val *= 1000
    if MIN_VALID_SALARY_FX <= val <= MAX_VALID_SALARY_FX:
        return val
    return None


def _detect_fx_currency(unit_str: Optional[str]) -> Optional[str]:
    u = (unit_str or "").lower().strip()
    if not u:
        return None
    if "$" in u or "usd" in u or "долл" in u:
        return "USD"
    if "€" in u or "eur" in u or "евро" in u:
        return "EUR"
    return None


_FX_CURRENCY_TOKEN = r"(?:\$|usd|€|eur)"
_FX_RANGE_RE = re.compile(
    rf"(?:^|(?<=[^\w]))(?:от\s+)?{_NUM_TOKEN}\s*({_FX_CURRENCY_TOKEN})?\s*(?:[-–—]|до)\s*{_NUM_TOKEN}\s*({_FX_CURRENCY_TOKEN})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)
_FX_FROM_RE = re.compile(
    rf"(?:^|(?<=[^\w]))от\s+{_NUM_TOKEN}\s*({_FX_CURRENCY_TOKEN})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)
_FX_TO_RE = re.compile(
    rf"(?:^|(?<=[^\w]))до\s+{_NUM_TOKEN}\s*({_FX_CURRENCY_TOKEN})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)
_FX_SINGLE_RE = re.compile(
    rf"(?:^|(?<=[^\w]))(?:(?:зп|з/п|зарплата|оклад|доход|ставка)\s*[:\-–—]?\s*)?{_NUM_TOKEN}\s*({_FX_CURRENCY_TOKEN})(?=$|[\s,.;:!?)/])",
    re.IGNORECASE,
)


def extract_ru_salary_range(text: str) -> Tuple[Optional[int], Optional[int], str]:
    """Extract RUB/USD/EUR salary range (salary_from, salary_to, currency) from free-form text."""
    if not text:
        return None, None, "RUR"

    normalized = text.replace("\u00a0", " ").replace("\u202f", " ")

    # 0. Foreign currency (USD / EUR) ranges & bounds:
    #    "от 4 500 до 6 000 $", "4500-6000$", "4 500$ - 6 000$", "от 3000 USD", "до 5 000 €", "4000 EUR"
    for match in _FX_RANGE_RE.finditer(normalized):
        num1, cur1, num2, cur2 = match.groups()
        currency = _detect_fx_currency(cur2) or _detect_fx_currency(cur1)
        if not currency:
            continue
        val1 = _parse_fx_amount(num1, None)
        val2 = _parse_fx_amount(num2, None)
        if val1 is not None and val2 is not None:
            if val1 <= val2:
                return val1, val2, currency
            return val2, val1, currency

    for match in _FX_FROM_RE.finditer(normalized):
        num1, cur1 = match.groups()
        currency = _detect_fx_currency(cur1)
        val = _parse_fx_amount(num1, None)
        if currency and val is not None:
            return val, None, currency

    for match in _FX_TO_RE.finditer(normalized):
        num1, cur1 = match.groups()
        currency = _detect_fx_currency(cur1)
        val = _parse_fx_amount(num1, None)
        if currency and val is not None:
            return None, val, currency

    for match in _FX_SINGLE_RE.finditer(normalized):
        num1, cur1 = match.groups()
        currency = _detect_fx_currency(cur1)
        val = _parse_fx_amount(num1, None)
        if currency and val is not None:
            return val, val, currency

    # 1. Explicit range: "45 000 - 65 000 ₽", "50-70к", "50–70 тыс. руб", "от 50 до 70к"
    for match in _SALARY_RANGE_RE.finditer(normalized):
        num1, unit1, num2, unit2 = match.groups()
        effective_unit1 = unit1
        if not effective_unit1 and _is_thousand_unit(unit2):
            digits1 = re.sub(r"\s+", "", num1)
            if digits1.isdigit() and int(digits1) < 1000:
                effective_unit1 = "к"
        val1 = _parse_amount(num1, effective_unit1)
        val2 = _parse_amount(num2, unit2)
        if val1 is not None and val2 is not None:
            if val1 <= val2:
                return val1, val2, "RUR"
            return val2, val1, "RUR"

    # 2. Lower bound: "от 45 000 ₽", "от 50000 руб", "от 60к"
    for match in _SALARY_FROM_RE.finditer(normalized):
        num1, unit1 = match.groups()
        val = _parse_amount(num1, unit1)
        if val is not None:
            return val, None, "RUR"

    # 3. Upper bound: "до 80 000 р", "до 90 тыс"
    for match in _SALARY_TO_RE.finditer(normalized):
        num1, unit1 = match.groups()
        val = _parse_amount(num1, unit1)
        if val is not None:
            return None, val, "RUR"

    # 4. Single salary mention: "зп 60к", "60 000 руб/мес"
    for match in _SALARY_SINGLE_RE.finditer(normalized):
        num1, unit1 = match.groups()
        val = _parse_amount(num1, unit1)
        if val is not None:
            return val, val, "RUR"

    return None, None, "RUR"


SUPPORT_CHAT_TITLE_PATTERNS: Tuple[str, ...] = (
    r"чат[\s-]?поддержк\w*",
    r"специалист\w*\s+(?:по\s+)?техническ\w*\s+поддержк\w*",
    r"специалист\w*\s+поддержк\w*",
    r"служб\w*\s+поддержк\w*",
    r"поддержк\w*\s+пользовател\w*",
    r"поддержк\w*\s+клиент\w*",
    r"тех\w*поддержк\w*",
    r"\bсаппорт\w*",
    r"\bsupport\b",
    r"оператор\w*\s+чат\w*",
    r"консультант\w*\s+(?:в\s+)?чат\w*",
    r"менеджер\w*\s+чат\w*",
)

SUPPORT_CHAT_DESC_PATTERNS: Tuple[str, ...] = (
    r"поддержк\w*\s+в\s+чат\w*",
    r"поддержк\w*\s+(?:пользовател\w*|клиент\w*)\s+в\s+чат\w*",
    r"оператор\w*\s+чат\w*",
    r"консультант\w*\s+(?:в\s+)?чат\w*",
    r"менеджер\w*\s+чат\w*",
    r"отвечать\s+в\s+чат\w*\s+поддержк\w*",
)

CATEGORY_PATTERNS: List[Tuple[str, Tuple[str, ...]]] = [
    (
        "moderator",
        (
            r"\bмодератор\w*",
            r"контент[\s-]?менеджер\w*",
            r"\bредактор\w*",
            r"администратор\w*\s+(?:сайт\w*|канал\w*|сообществ\w*|групп\w*|телеграм\w*|telegram|тг)",
        ),
    ),
    (
        "assistant",
        (
            r"\bассистент\w*",
            r"личн\w*\s+помощник\w*",
            r"бизнес[\s-]?ассистент\w*",
            r"оператор\w*\s+пк\b",
            r"ввод\w*\s+данных",
            r"менеджер\w*\s+маркетплейс\w*",
        ),
    ),
    (
        "it",
        (
            r"\bpython\b",
            r"\bfrontend\b",
            r"\bbackend\b",
            r"\bdevops\b",
            r"\bdevsecops\b",
            r"\bqa\b",
            r"\bтестировщик\w*",
            r"\bразработчик\w*",
            r"\bпрограммист\w*",
            r"\bаналитик\w*",
            r"\bбизнес[\s-]?аналитик\w*",
            r"аналитик\w*\s+данных",
            r"системн\w*\s+аналитик\w*",
            r"\bdwh\b",
            r"\bdata\s+scientist\b",
            r"\bdata\s+analyst\b",
            r"архитектор\w*\s+по\b",
            r"сетев\w+\s+инженер\w*",
            r"\bai[-\s]?разработчик\w*",
            r"\bai[-\s]?автоматизатор\w*",
            r"\b1c\s+developer\b",
            r"\b1с\s+разработчик\w*",
            r"(?<!\w)1[сc](?!\w)",
        ),
    ),
    (
        "design_marketing",
        (
            r"\bдизайнер\w*",
            r"\bsmm\b",
            r"\bсмм\b",
            r"\bтаргетолог\w*",
            r"\bмаркетолог\w*",
            r"\bcrm[-\s]?маркетолог\w*",
            r"\bкопирайтер\w*",
            r"\bseo\b",
            r"таргетирован\w+\s+реклам\w*",
            r"интернет[\s-]?реклам\w*",
            r"медийн\w+\s+реклам\w*",
            r"\bprogrammatic\b",
            r"\bdigital[-\s]?стратег\w*",
            r"\be[-\s]?commerce\b",
            r"медиапланировани\w*",
        ),
    ),
    (
        "sales",
        (
            r"менеджер\w*\s+по\s+продаж\w*",
            r"\bтелемаркетолог\w*",
            r"аккаунт[\s-]?менеджер\w*",
            r"\bb2b\b",
            r"\bсейлз\w*",
        ),
    ),
]


_ASSISTANT_FALSE_POSITIVE_RE = re.compile(
    r"(?:\b(?:ai|ии|бот)[\s-]?ассистент\w*|\bассистент\w*\s+для\s+автоотклик\w*)",
    re.IGNORECASE,
)


def detect_vacancy_categories(title: str, description: str = "") -> List[str]:
    """Classify vacancy into one or more normalized category tags."""
    title_norm = (title or "").lower().replace("ё", "е")
    desc_norm = (description or "").lower().replace("ё", "е")
    combined = f"{title_norm} {desc_norm}"
    combined_no_ai_assistant = _ASSISTANT_FALSE_POSITIVE_RE.sub(" ", combined)
    matched: List[str] = []

    if any(re.search(pat, title_norm) for pat in SUPPORT_CHAT_TITLE_PATTERNS) or any(
        re.search(pat, desc_norm) for pat in SUPPORT_CHAT_DESC_PATTERNS
    ):
        matched.append("support_chat")

    for category, patterns in CATEGORY_PATTERNS:
        target_text = combined_no_ai_assistant if category == "assistant" else combined
        for pat in patterns:
            if re.search(pat, target_text):
                matched.append(category)
                break
    return matched or ["other"]
