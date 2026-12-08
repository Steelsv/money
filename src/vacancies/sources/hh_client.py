from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import re
from typing import Any, Dict, List, Optional, Set

import httpx

from src.scraper import clean_html
from src.vacancies.models import (
    NormalizedVacancy,
    compute_vacancy_content_hash,
    detect_vacancy_categories,
)

logger = logging.getLogger(__name__)

HH_API_BASE = "https://api.hh.ru/vacancies"


def _parse_hh_datetime(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace("Z", "+00:00")
    # Handle +0300 -> +03:00 for broad Python compatibility
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _extract_snippet_text(item: Dict[str, Any]) -> str:
    snippet = item.get("snippet") or {}
    parts = [
        clean_html(str(snippet.get("requirement") or "")),
        clean_html(str(snippet.get("responsibility") or "")),
    ]
    return " ".join(p for p in parts if p).strip()


def _normalize_hh_vacancy(
    search_item: Dict[str, Any],
    detail_item: Optional[Dict[str, Any]],
) -> NormalizedVacancy:
    src = detail_item or search_item
    vacancy_id = str(src.get("id") or search_item.get("id") or "")
    title = clean_html(str(src.get("name") or search_item.get("name") or "")).strip()

    employer = src.get("employer") or search_item.get("employer") or {}
    employer_id = str(employer["id"]) if employer.get("id") is not None else None
    employer_name = str(employer["name"]).strip() if employer.get("name") else None

    salary = src.get("salary") or search_item.get("salary") or {}
    salary_from = int(salary["from"]) if salary.get("from") is not None else None
    salary_to = int(salary["to"]) if salary.get("to") is not None else None
    raw_currency = str(salary.get("currency") or "RUR").upper()
    currency = "RUR" if raw_currency == "RUB" else raw_currency

    area = src.get("area") or search_item.get("area") or {}
    city_or_region = str(area["name"]).strip() if area.get("name") else None

    raw_work_formats = src.get("work_format") or search_item.get("work_format") or []
    work_format_ids = [
        str(wf["id"])
        for wf in raw_work_formats
        if isinstance(wf, dict) and wf.get("id")
    ]

    if detail_item and detail_item.get("description"):
        description_clean = clean_html(str(detail_item.get("description") or ""))
    else:
        description_clean = _extract_snippet_text(search_item)

    published_at = _parse_hh_datetime(
        src.get("published_at") or search_item.get("published_at")
    )
    url = str(
        src.get("alternate_url")
        or search_item.get("alternate_url")
        or f"https://hh.ru/vacancy/{vacancy_id}"
    )

    categories = detect_vacancy_categories(title, description_clean)
    content_hash = compute_vacancy_content_hash(employer_name, title, description_clean)

    return NormalizedVacancy(
        source="hh",
        external_id=vacancy_id,
        content_hash=content_hash,
        title=title,
        employer_id=employer_id,
        employer_name=employer_name,
        salary_from=salary_from,
        salary_to=salary_to,
        currency=currency,
        city_or_region=city_or_region,
        url=url,
        description_clean=description_clean,
        work_format_ids=work_format_ids,
        categories=categories,
        published_at=published_at,
    )


async def fetch_hh_remote_vacancies(
    client: httpx.AsyncClient,
    user_agent: str,
    access_token: str = "",
    area: int = 113,
    per_page: int = 50,
    period_days: int = 1,
    search_text: Optional[str] = None,
    known_external_ids: Optional[Set[str]] = None,
    blocked_employer_ids: Optional[Set[str]] = None,
    max_details: int = 25,
    detail_delay_sec: float = 0.35,
    stats_out: Optional[Dict[str, Any]] = None,
) -> List[NormalizedVacancy]:
    """Two-phase hh.ru remote vacancy fetcher (search -> filtered detail fetch)."""
    stats: Dict[str, Any] = {
        "raw_count": 0,
        "fetched_count": 0,
        "skipped_known": 0,
        "skipped_blocked": 0,
        "detail_fetched": 0,
        "detail_fallbacks": 0,
        "detail_rate_limited": False,
        "errors": [],
    }
    if stats_out is not None:
        stats_out.update(stats)
        stats = stats_out

    headers: Dict[str, str] = {
        "HH-User-Agent": user_agent,
        "User-Agent": user_agent,
        "Accept": "application/json",
    }
    token = (access_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    params: Dict[str, Any] = {
        "area": area,
        "schedule": "remote",
        "order_by": "publication_time",
        "per_page": per_page,
        "period": period_days,
    }
    if search_text:
        params["text"] = search_text

    # Phase 1: Search
    try:
        resp = await client.get(HH_API_BASE, params=params, headers=headers)
    except Exception as exc:
        msg = f"search network error: {exc}"
        logger.warning(f"[vacancies.hh] {msg}")
        stats["errors"].append(msg)
        return []

    if resp.status_code != 200:
        msg = f"search HTTP {resp.status_code}"
        logger.warning(f"[vacancies.hh] {msg}")
        stats["errors"].append(msg)
        return []

    try:
        payload = resp.json()
    except Exception as exc:
        msg = f"search invalid JSON: {exc}"
        logger.warning(f"[vacancies.hh] {msg}")
        stats["errors"].append(msg)
        return []

    items = payload.get("items") or []
    stats["raw_count"] = len(items)

    known_ids = known_external_ids or set()
    blocked_emps = blocked_employer_ids or set()

    candidates: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        vac_id = str(item.get("id") or "")
        if not vac_id:
            continue
        if vac_id in known_ids:
            stats["skipped_known"] += 1
            continue
        emp = item.get("employer") or {}
        emp_id = str(emp["id"]) if emp.get("id") is not None else None
        if emp_id and emp_id in blocked_emps:
            stats["skipped_blocked"] += 1
            continue
        candidates.append(item)

    # Phase 2: Fetch full descriptions for up to max_details candidates
    results: List[NormalizedVacancy] = []
    rate_limited = False

    for idx, item in enumerate(candidates[:max_details]):
        vac_id = str(item["id"])
        detail_data: Optional[Dict[str, Any]] = None

        if rate_limited:
            stats["detail_fallbacks"] += 1
        else:
            if idx > 0 and detail_delay_sec > 0:
                await asyncio.sleep(detail_delay_sec)
            try:
                detail_resp = await client.get(f"{HH_API_BASE}/{vac_id}", headers=headers)
                if detail_resp.status_code == 200:
                    detail_data = detail_resp.json()
                    stats["detail_fetched"] += 1
                elif detail_resp.status_code in (403, 429):
                    rate_limited = True
                    stats["detail_rate_limited"] = True
                    stats["detail_fallbacks"] += 1
                    stats["errors"].append(f"detail HTTP {detail_resp.status_code} on {vac_id}")
                    logger.warning(
                        f"[vacancies.hh] Detail fetch rate-limited/blocked "
                        f"(HTTP {detail_resp.status_code}) on {vac_id}; falling back to snippets."
                    )
                else:
                    stats["detail_fallbacks"] += 1
                    stats["errors"].append(f"detail HTTP {detail_resp.status_code} on {vac_id}")
            except Exception as exc:
                stats["detail_fallbacks"] += 1
                stats["errors"].append(f"detail error on {vac_id}: {exc}")

        results.append(_normalize_hh_vacancy(item, detail_data))

    stats["fetched_count"] = len(results)
    return results
