from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, Dict, List, Optional, Set

import httpx

from src.scraper import clean_html
from src.vacancies.models import (
    NormalizedVacancy,
    compute_vacancy_content_hash,
    detect_vacancy_categories,
    extract_ru_salary_range,
    strip_leading_emojis,
)

logger = logging.getLogger(__name__)

KADROF_WORK_URL = "https://www.kadrof.ru/work"
_KADROF_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7",
}

_BLOCK_SPLIT_RE = re.compile(r'<div\s+class="post\s+project-list">', re.IGNORECASE)
_TITLE_LINK_RE = re.compile(
    r'<h6[^>]*>\s*<a[^>]+href="(/work/(\d+)[^"]*)"[^>]*>(.*?)</a>\s*</h6>',
    re.IGNORECASE | re.DOTALL,
)
_DATE_RE = re.compile(r'<div\s+class="date"[^>]*>(.*?)</div>', re.IGNORECASE | re.DOTALL)
_BUDGET_RE = re.compile(r'<div\s+class="budget"[^>]*>(.*?)</div>', re.IGNORECASE | re.DOTALL)
_DESC_RE = re.compile(
    r'<div\s+class="clear"\s*>\s*</div>(.*?)<div\s+class="project-info"',
    re.IGNORECASE | re.DOTALL,
)
_POSTER_RE = re.compile(
    r'<div\s+class="poster"[^>]*>\s*(?:<a[^>]*>)?([^<]+)',
    re.IGNORECASE | re.DOTALL,
)
_RU_DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})\s+в\s+(\d{2}):(\d{2})")
_MSK_TZ = timezone(timedelta(hours=3))


def _parse_kadrof_date(raw_date: str) -> Optional[datetime]:
    cleaned = clean_html(raw_date).strip()
    m = _RU_DATE_RE.search(cleaned)
    if not m:
        return None
    try:
        day, month, year, hour, minute = (int(g) for g in m.groups())
        dt = datetime(year, month, day, hour, minute, tzinfo=_MSK_TZ)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def parse_kadrof_work_html(
    page_html: str,
    *,
    known_external_ids: Optional[Set[str]] = None,
    limit: int = 30,
) -> tuple[List[NormalizedVacancy], int, int]:
    """Parse Kadrof.ru/work HTML into NormalizedVacancy list.

    Returns (vacancies, raw_count, skipped_known).
    """
    known = known_external_ids or set()
    parts = _BLOCK_SPLIT_RE.split(page_html or "")
    blocks = parts[1:] if len(parts) > 1 else []
    raw_count = len(blocks)
    skipped_known = 0
    results: List[NormalizedVacancy] = []
    seen_ids: Set[str] = set()

    for block in blocks:
        if len(results) >= int(limit):
            break
        m_title = _TITLE_LINK_RE.search(block)
        if not m_title:
            continue
        href, ext_id, raw_title = m_title.group(1), m_title.group(2), m_title.group(3)
        if not ext_id or ext_id in seen_ids:
            continue
        if ext_id in known:
            skipped_known += 1
            continue

        title = strip_leading_emojis(clean_html(raw_title)).strip()
        if not title:
            continue

        m_desc = _DESC_RE.search(block)
        description_clean = clean_html(m_desc.group(1)).strip() if m_desc else ""

        m_budget = _BUDGET_RE.search(block)
        budget_text = clean_html(m_budget.group(1)).strip() if m_budget else ""
        sal_from, sal_to, sal_cur = extract_ru_salary_range(
            f"{budget_text}\n{title}\n{description_clean}"
        )

        m_date = _DATE_RE.search(block)
        published_at = _parse_kadrof_date(m_date.group(1)) if m_date else None

        m_poster = _POSTER_RE.search(block)
        employer_name = clean_html(m_poster.group(1)).strip()[:120] if m_poster else None
        if employer_name == "":
            employer_name = None

        url = f"https://www.kadrof.ru{href}" if href.startswith("/") else href
        categories = detect_vacancy_categories(title, description_clean)
        content_hash = compute_vacancy_content_hash(
            title=title,
            employer_name=employer_name,
            description_clean=description_clean,
        )

        seen_ids.add(ext_id)
        results.append(
            NormalizedVacancy(
                source="kadrof",
                external_id=ext_id,
                content_hash=content_hash,
                title=title[:200],
                employer_name=employer_name,
                url=url,
                description_clean=description_clean[:3000],
                salary_from=sal_from,
                salary_to=sal_to,
                currency=sal_cur or "RUR",
                work_format_ids=["REMOTE"],
                categories=categories,
                published_at=published_at,
            )
        )

    return results, raw_count, skipped_known


async def fetch_kadrof_remote_vacancies(
    client: httpx.AsyncClient,
    known_external_ids: Optional[Set[str]] = None,
    limit: int = 30,
    stats_out: Optional[Dict[str, Any]] = None,
) -> List[NormalizedVacancy]:
    """Fetch and normalize remote RU vacancies from Kadrof.ru/work."""
    stats: Dict[str, Any] = {
        "raw_count": 0,
        "fetched_count": 0,
        "skipped_known": 0,
        "errors": [],
    }
    if stats_out is not None:
        stats_out.update(stats)
        stats = stats_out

    try:
        resp = await client.get(
            KADROF_WORK_URL,
            headers=_KADROF_HEADERS,
            timeout=15.0,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            err = f"HTTP {resp.status_code}"
            stats["errors"].append(err)
            logger.warning(f"[vacancies/kadrof] Returned {err}; skipping.")
            return []
        vacancies, raw_count, skipped_known = parse_kadrof_work_html(
            resp.text,
            known_external_ids=known_external_ids,
            limit=limit,
        )
        stats["raw_count"] = raw_count
        stats["skipped_known"] = skipped_known
        stats["fetched_count"] = len(vacancies)
        return vacancies
    except httpx.TimeoutException:
        stats["errors"].append("Timeout")
        logger.warning("[vacancies/kadrof] Request timed out; skipping.")
        return []
    except httpx.HTTPError as exc:
        err = f"HTTP error: {exc}"
        stats["errors"].append(err)
        logger.warning(f"[vacancies/kadrof] {err}; skipping.")
        return []
    except Exception as exc:
        err = f"Parse error: {exc}"
        stats["errors"].append(err)
        logger.warning(f"[vacancies/kadrof] {err}; skipping.")
        return []
