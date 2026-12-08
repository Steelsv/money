from __future__ import annotations

from typing import List, Tuple

from src.vacancies.models import NormalizedVacancy
from src.vacancies.storage import VacUser, VacUserFilter


_CURRENCY_TO_RUB = {
    "RUR": 1.0,
    "RUB": 1.0,
    "USD": 90.0,
    "EUR": 98.0,
}


def _normalize_text(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


def match_vacancy_for_user(
    vacancy: NormalizedVacancy,
    user: VacUser,
    user_filter: VacUserFilter,
) -> bool:
    """Return True if a vacancy satisfies all access, antifraud, and personal filter rules."""
    # 1. Access & active status
    if user.access_status != "approved" or not user.is_active:
        return False

    # 2. Antifraud gate: only clean vacancies are delivered to DM
    if vacancy.bait_verdict != "clean":
        return False

    # 3. Strict remote check
    if user_filter.strict_remote_only:
        if vacancy.is_courier_or_field:
            return False
        if vacancy.work_format_ids and "REMOTE" not in vacancy.work_format_ids:
            return False

    # 4. Calls & sales flags
    if user_filter.no_calls and vacancy.has_calls:
        return False
    if user_filter.no_sales and vacancy.has_sales:
        return False

    # 4.1. No-experience & no-portfolio filter (blocks middle_plus & portfolio; allows no_exp / junior / unknown)
    if user_filter.no_experience_only:
        if vacancy.requires_portfolio or vacancy.experience_level == "middle_plus":
            return False
        if vacancy.experience_level not in ("no_exp", "junior", "unknown"):
            return False

    # 4.2. Minimum quality score gate
    if user_filter.min_quality_score > 0:
        if vacancy.quality_score < user_filter.min_quality_score:
            return False

    # 5. Personal exclude keywords
    haystack = _normalize_text(
        f"{vacancy.title} {vacancy.description_clean} {vacancy.employer_name or ''}"
    )
    for kw in user_filter.exclude_keywords or ():
        norm_kw = _normalize_text(kw).strip()
        if norm_kw and norm_kw in haystack:
            return False

    # 6. Minimum salary check
    if user_filter.min_salary_rub > 0:
        if vacancy.salary_from is None and vacancy.salary_to is None:
            if not user_filter.include_no_salary:
                return False
        else:
            effective_salary = max(
                v for v in (vacancy.salary_from, vacancy.salary_to) if v is not None
            )
            rate = _CURRENCY_TO_RUB.get((vacancy.currency or "RUR").upper(), 1.0)
            if int(effective_salary * rate) < user_filter.min_salary_rub:
                return False

    # 7. Categories & include keywords
    _cat_aliases = {"moderation": "moderator"}
    selected_categories = [
        _cat_aliases.get(c, c) for c in (user_filter.categories or ()) if c
    ]
    include_keywords = [
        _normalize_text(kw).strip()
        for kw in (user_filter.include_keywords or ())
        if kw and kw.strip()
    ]

    if not selected_categories and not include_keywords:
        return True

    cat_match = bool(set(selected_categories) & set(vacancy.categories or ()))
    kw_match = any(kw in haystack for kw in include_keywords)

    if selected_categories and not include_keywords:
        return cat_match
    if include_keywords and not selected_categories:
        return kw_match
    return cat_match or kw_match


def match_vacancies_fanout(
    saved_vacancies: List[Tuple[int, NormalizedVacancy]],
    subscribers: List[Tuple[VacUser, VacUserFilter]],
) -> List[Tuple[int, int]]:
    """Compute (user_id, vacancy_id) delivery pairs for all matching subscribers."""
    pairs: List[Tuple[int, int]] = []
    for vac_id, vacancy in saved_vacancies:
        if vacancy.bait_verdict != "clean":
            continue
        for user, user_filter in subscribers:
            if match_vacancy_for_user(vacancy, user, user_filter):
                pairs.append((user.telegram_id, vac_id))
    return pairs
