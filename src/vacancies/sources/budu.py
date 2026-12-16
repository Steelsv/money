from __future__ import annotations

import base64
import json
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

BUDU_VACANCIES_URL = "https://budu.jobs/vacancies"
_BUDU_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7",
}

_INITIAL_STATE_RE = re.compile(r"window\.INITIAL_APP_STATE\s*=\s*'([^']+)'")
_REMOTE_TEXT_RE = re.compile(r"(?:удален\w*|удалён\w*|\bremote\b)", re.IGNORECASE)


def _decode_transit_cache_idx(code: str) -> int:
    s = code[1:]
    if len(s) == 1:
        return ord(s[0]) - 48
    return (ord(s[0]) - 48) * 44 + (ord(s[1]) - 48)


def _decode_transit(obj: Any, cache: Optional[List[str]] = None, is_key: bool = False) -> Any:
    if cache is None:
        cache = []
    if isinstance(obj, str):
        if obj.startswith("^") and len(obj) >= 2 and obj != "^ ":
            idx = _decode_transit_cache_idx(obj)
            return cache[idx] if 0 <= idx < len(cache) else obj
        if len(obj) >= 4 and (
            is_key or obj.startswith("~:") or obj.startswith("~$") or obj.startswith("~#")
        ):
            cache.append(obj)
        return obj
    if isinstance(obj, list):
        if obj and obj[0] == "^ ":
            res: Dict[Any, Any] = {}
            for i in range(1, len(obj) - 1, 2):
                k = _decode_transit(obj[i], cache, is_key=True)
                v = _decode_transit(obj[i + 1], cache, is_key=False)
                res[k] = v
            return res
        return [_decode_transit(x, cache, is_key=False) for x in obj]
    return obj


def _extract_budu_salary(raw_sal: Any, fallback_text: str) -> tuple[Optional[int], Optional[int], str]:
    if isinstance(raw_sal, list) and len(raw_sal) >= 2:
        s_from = raw_sal[0] if isinstance(raw_sal[0], (int, float)) and raw_sal[0] > 0 else None
        s_to = raw_sal[1] if isinstance(raw_sal[1], (int, float)) and raw_sal[1] > 0 else None
        if s_from is not None or s_to is not None:
            return (
                int(s_from) if s_from is not None else None,
                int(s_to) if s_to is not None else None,
                "RUR",
            )
    return extract_ru_salary_range(fallback_text)


def parse_budu_vacancies_html(
    page_html: str,
    *,
    known_external_ids: Optional[Set[str]] = None,
    limit: int = 30,
) -> tuple[List[NormalizedVacancy], int, int]:
    """Parse budu.jobs/vacancies SSR Fulcro Transit state into remote NormalizedVacancy list.

    Returns (vacancies, raw_count, skipped_known).
    """
    m = _INITIAL_STATE_RE.search(page_html or "")
    if not m:
        return [], 0, 0

    decoded_bytes = base64.b64decode(m.group(1))
    raw_json = json.loads(decoded_bytes.decode("utf-8"))
    state = _decode_transit(raw_json)
    if not isinstance(state, dict):
        return [], 0, 0

    vac_map = state.get("~:vacancy/id")
    if not isinstance(vac_map, dict):
        return [], 0, 0

    known = known_external_ids or set()
    raw_count = len(vac_map)
    skipped_known = 0
    results: List[NormalizedVacancy] = []
    seen_ids: Set[str] = set()

    for raw_vid, item in vac_map.items():
        if len(results) >= int(limit):
            break
        if not isinstance(item, dict):
            continue
        ext_id = str(raw_vid or "").strip()
        if ext_id.startswith("~u"):
            ext_id = ext_id[2:]
        if not ext_id or ext_id in seen_ids:
            continue
        if ext_id in known:
            skipped_known += 1
            continue

        title = strip_leading_emojis(clean_html(str(item.get("~:vacancy/title") or ""))).strip()
        summary = clean_html(str(item.get("~:vacancy/summary") or "")).strip()
        if not title:
            continue

        is_remote_flag = bool(item.get("~:vacancy/remote?"))
        if not is_remote_flag and not _REMOTE_TEXT_RE.search(f"{title}\n{summary}"):
            continue

        employer_raw = clean_html(str(item.get("~:company/name") or "")).strip()
        employer_name = employer_raw[:120] if employer_raw else None
        url = str(item.get("~:vacancy/url") or "").strip() or f"https://budu.jobs/vacancy/{ext_id}"
        sal_from, sal_to, sal_cur = _extract_budu_salary(
            item.get("~:vacancy/salary"), f"{title}\n{summary}"
        )
        categories = detect_vacancy_categories(title, summary)
        content_hash = compute_vacancy_content_hash(
            title=title,
            employer_name=employer_name,
            description_clean=summary,
        )

        seen_ids.add(ext_id)
        results.append(
            NormalizedVacancy(
                source="budu",
                external_id=ext_id,
                content_hash=content_hash,
                title=title[:200],
                employer_name=employer_name,
                url=url,
                description_clean=summary[:3000],
                salary_from=sal_from,
                salary_to=sal_to,
                currency=sal_cur or "RUR",
                work_format_ids=["REMOTE"],
                categories=categories,
                published_at=None,
            )
        )

    return results, raw_count, skipped_known


async def fetch_budu_remote_vacancies(
    client: httpx.AsyncClient,
    known_external_ids: Optional[Set[str]] = None,
    limit: int = 30,
    stats_out: Optional[Dict[str, Any]] = None,
) -> List[NormalizedVacancy]:
    """Fetch and normalize remote RU vacancies from budu.jobs/vacancies."""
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
            BUDU_VACANCIES_URL,
            headers=_BUDU_HEADERS,
            timeout=15.0,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            err = f"HTTP {resp.status_code}"
            stats["errors"].append(err)
            logger.warning(f"[vacancies/budu] Returned {err}; skipping.")
            return []
        vacancies, raw_count, skipped_known = parse_budu_vacancies_html(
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
        logger.warning("[vacancies/budu] Request timed out; skipping.")
        return []
    except httpx.HTTPError as exc:
        err = f"HTTP error: {exc}"
        stats["errors"].append(err)
        logger.warning(f"[vacancies/budu] {err}; skipping.")
        return []
    except Exception as exc:
        err = f"Parse error: {exc}"
        stats["errors"].append(err)
        logger.warning(f"[vacancies/budu] {err}; skipping.")
        return []
