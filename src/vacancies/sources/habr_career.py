from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import re
from typing import Any, Dict, List, Optional, Set

import feedparser
import httpx

from src.scraper import clean_html
from src.vacancies.models import (
    NormalizedVacancy,
    compute_vacancy_content_hash,
    detect_vacancy_categories,
    extract_ru_salary_range,
    strip_leading_emojis,
)
from src.vacancies.quality import normalize_habr_skills_block

logger = logging.getLogger(__name__)

HABR_CAREER_RSS_URL = "https://career.habr.com/vacancies/rss?remote=true&currency=RUR&type=all"

_HABR_VACANCY_ID_RE = re.compile(r"/vacancies/(\d+)")
_HABR_TITLE_WRAP_RE = re.compile(r"^\s*Требуется\s*[«\"]([^»\"]+)[»\"]\s*", re.IGNORECASE)
_EMPLOYER_FROM_DESC_RE = re.compile(
    r"(?:компания|работодатель)\s*[:—\-]\s*([^\n.;,]{2,80})",
    re.IGNORECASE,
)
_HABR_EMPTY_SKILLS_RE = re.compile(
    r"(?:^|\s)(?:Требуемые\s+)?[Нн]авыки\s*:\s*[.,;\s]*(?=$|\n)",
    re.IGNORECASE,
)
_HABR_LEADING_CITY_RE = re.compile(
    r"^\s*[А-ЯЁA-Z][а-яёa-z-]+(?:\s+[А-ЯЁA-Z][а-яёa-z-]+)?\s*\((?:Россия|РФ|Беларусь|Казахстан|Удалённо|Удаленно)[^)]*\)\.?\s*",
    re.IGNORECASE,
)
_HABR_SALARY_PART_RE = re.compile(
    r"(?:(?:от|до)\s+\d|\d[\d\s\u00a0\u202f]*(?:₽|руб(?:\.|лей|ля)?|р\.|\$|usd|€|eur))",
    re.IGNORECASE,
)
_HABR_PAREN_RE = re.compile(r"\(([^()]+)\)")


def _strip_salary_from_habr_title(title: str) -> str:
    """Remove salary ranges inside parentheses while keeping city names like '(Москва)'."""

    def _replace_paren(match: re.Match[str]) -> str:
        inner = match.group(1) or ""
        if not _HABR_SALARY_PART_RE.search(inner):
            return match.group(0)
        kept = [
            part.strip()
            for part in inner.split(",")
            if part.strip() and not _HABR_SALARY_PART_RE.search(part)
        ]
        return f"({', '.join(kept)})" if kept else ""

    cleaned = _HABR_PAREN_RE.sub(_replace_paren, title)
    return re.sub(r"\s+", " ", cleaned).strip()


def _clean_habr_title(raw_title: str, *, strip_salary: bool = True) -> str:
    title = clean_html(raw_title).strip()
    m = _HABR_TITLE_WRAP_RE.match(title)
    if m:
        role = m.group(1).strip()
        rest = title[m.end() :].strip()
        title = f"{role} {rest}".strip() if rest else role
    if strip_salary:
        title = _strip_salary_from_habr_title(title)
    title = strip_leading_emojis(title)
    return re.sub(r"\s+", " ", title).strip()


def _extract_habr_external_id(entry: Any, link: str) -> str:
    if link:
        m = _HABR_VACANCY_ID_RE.search(link)
        if m:
            return m.group(1)
    entry_id = str(entry.get("id") or entry.get("guid") or "").strip()
    if entry_id:
        m = _HABR_VACANCY_ID_RE.search(entry_id)
        if m:
            return m.group(1)
        return entry_id[:64]
    basis = link or str(entry.get("title") or "")
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _extract_habr_employer(entry: Any, title: str, description_clean: str) -> Optional[str]:
    author = clean_html(str(entry.get("author") or "")).strip()
    if author:
        return author[:120]

    m = _EMPLOYER_FROM_DESC_RE.search(description_clean)
    if m:
        candidate = m.group(1).strip(" \"'«»")
        if candidate:
            return candidate[:120]

    # Fallback: "Role — Company" or "Role (Company)" in title
    m_paren = re.search(r"\(([^()]{2,60})\)\s*$", title)
    if m_paren:
        candidate = m_paren.group(1).strip()
        if candidate and not re.search(r"\d|руб|₽|remote|удалён|удален", candidate, re.IGNORECASE):
            return candidate[:120]

    return None


def _parse_published_at(entry: Any) -> Optional[datetime]:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed and len(parsed) >= 6:
        try:
            return datetime(*parsed[:6], tzinfo=timezone.utc)
        except Exception:
            return None
    return None


async def fetch_habr_remote_vacancies(
    client: httpx.AsyncClient,
    known_external_ids: Optional[Set[str]] = None,
    limit: int = 30,
    stats_out: Optional[Dict[str, Any]] = None,
) -> List[NormalizedVacancy]:
    """Fetch and normalize remote RU vacancies from Habr Career RSS feed."""
    stats: Dict[str, Any] = {
        "raw_count": 0,
        "fetched_count": 0,
        "skipped_known": 0,
        "errors": [],
    }
    if stats_out is not None:
        stats_out.update(stats)
        stats = stats_out

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadRadar/1.0",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }

    try:
        resp = await client.get(HABR_CAREER_RSS_URL, headers=headers, follow_redirects=True)
    except Exception as exc:
        msg = f"network error: {exc}"
        logger.warning(f"[vacancies.habr] {msg}")
        stats["errors"].append(msg)
        return []

    if resp.status_code != 200:
        msg = f"HTTP {resp.status_code}"
        logger.warning(f"[vacancies.habr] {msg}")
        stats["errors"].append(msg)
        return []

    feed = feedparser.parse(resp.text)
    entries = list(getattr(feed, "entries", None) or [])
    stats["raw_count"] = len(entries)

    known_ids = known_external_ids or set()
    results: List[NormalizedVacancy] = []

    for entry in entries[: max(0, int(limit))]:
        link = str(entry.get("link") or "").strip()
        external_id = _extract_habr_external_id(entry, link)
        if not external_id:
            continue

        if external_id in known_ids:
            stats["skipped_known"] += 1
            continue

        raw_title = str(entry.get("title") or "")
        title_with_salary = _clean_habr_title(raw_title, strip_salary=False)
        title = _clean_habr_title(raw_title, strip_salary=True)
        if not title:
            continue

        raw_desc = str(entry.get("summary") or entry.get("description") or "")
        raw_desc_clean = clean_html(raw_desc).strip()
        salary_from, salary_to, currency = extract_ru_salary_range(
            f"{title_with_salary} {raw_desc_clean}"
        )

        description_clean = _HABR_LEADING_CITY_RE.sub("", raw_desc_clean)
        description_clean = normalize_habr_skills_block(description_clean)
        description_clean = _HABR_EMPTY_SKILLS_RE.sub("", description_clean).strip()

        employer_name = _extract_habr_employer(entry, title, description_clean)
        published_at = _parse_published_at(entry)
        categories = detect_vacancy_categories(title, description_clean)
        content_hash = compute_vacancy_content_hash(employer_name, title, description_clean)

        results.append(
            NormalizedVacancy(
                source="habr",
                external_id=external_id,
                content_hash=content_hash,
                title=title,
                employer_id=None,
                employer_name=employer_name,
                salary_from=salary_from,
                salary_to=salary_to,
                currency=currency,
                city_or_region="РФ / Удалённо",
                url=link,
                description_clean=description_clean,
                work_format_ids=["REMOTE"],
                categories=categories,
                published_at=published_at,
            )
        )

    stats["fetched_count"] = len(results)
    return results
