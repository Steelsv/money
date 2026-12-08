from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import logging
import re
from typing import Any, Dict, List, Optional, Set

import httpx

from src.scraper import _TelegramChannelParser
from src.vacancies.models import (
    NormalizedVacancy,
    compute_vacancy_content_hash,
    detect_vacancy_categories,
    extract_ru_salary_range,
)

logger = logging.getLogger(__name__)

MIN_POST_TEXT_LEN = 80
MAX_TITLE_LEN = 140

TG_PROMO_MARKERS = (
    "erid:",
    "#реклама",
    "реклама.",
    "подпишись на канал",
    "розыгрыш",
)

_LEADING_NOISE_RE = re.compile(r"^[\s🔥⚡💼🚀✅📌📍⭐️🌟💎🎯👉👉🏻👇📢❗‼️•\-–—|/:]+")


def _extract_tg_title(text: str) -> str:
    for line in text.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        cleaned = _LEADING_NOISE_RE.sub("", cleaned).strip()
        # Strip leading hashtag tokens (e.g. "#вакансия #удаленка Менеджер")
        cleaned = re.sub(r"^(?:#[\wа-яА-ЯёЁ]+\s*)+", "", cleaned).strip()
        cleaned = _LEADING_NOISE_RE.sub("", cleaned).strip()
        if cleaned and not cleaned.startswith("#"):
            if len(cleaned) > MAX_TITLE_LEN:
                return cleaned[: MAX_TITLE_LEN - 3].rstrip() + "..."
            return cleaned
    fallback = re.sub(r"\s+", " ", text).strip()
    if len(fallback) > MAX_TITLE_LEN:
        return fallback[: MAX_TITLE_LEN - 3].rstrip() + "..."
    return fallback


def _is_promo_post(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in TG_PROMO_MARKERS)


async def fetch_tg_job_channels(
    client: httpx.AsyncClient,
    channels: List[str],
    known_external_ids: Optional[Set[str]] = None,
    max_age_hours: int = 48,
    stats_out: Optional[Dict[str, Any]] = None,
) -> List[NormalizedVacancy]:
    """Fetch and normalize remote RU job posts from public Telegram channels (t.me/s/)."""
    stats: Dict[str, Any] = {
        "channels_checked": 0,
        "raw_count": 0,
        "fetched_count": 0,
        "skipped_known": 0,
        "skipped_age": 0,
        "skipped_short": 0,
        "skipped_promo": 0,
        "errors": [],
    }
    if stats_out is not None:
        stats_out.update(stats)
        stats = stats_out

    normalized_channels = [c.strip().lstrip("@") for c in channels if c and c.strip().lstrip("@")]
    if not normalized_channels:
        return []

    known_ids = known_external_ids or set()
    now = datetime.now(timezone.utc)
    max_age = timedelta(hours=max_age_hours)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadRadar/1.0"}

    results: List[NormalizedVacancy] = []

    for channel in normalized_channels:
        url = f"https://t.me/s/{channel}"
        try:
            resp = await client.get(url, headers=headers, follow_redirects=True)
        except Exception as exc:
            msg = f"@{channel} network error: {exc}"
            logger.warning(f"[vacancies.tg] {msg}")
            stats["errors"].append(msg)
            continue

        if resp.status_code == 429:
            msg = f"@{channel} HTTP 429"
            logger.warning(f"[vacancies.tg] {msg}; stopping TG poll.")
            stats["errors"].append(msg)
            break

        if resp.status_code != 200:
            msg = f"@{channel} HTTP {resp.status_code}"
            logger.warning(f"[vacancies.tg] {msg}")
            stats["errors"].append(msg)
            continue

        stats["channels_checked"] += 1
        parser = _TelegramChannelParser()
        parser.feed(resp.text)
        stats["raw_count"] += len(parser.posts)

        for post in parser.posts:
            data_post = (post.get("data_post") or "").strip()
            raw_text = html.unescape(post.get("text") or "").strip()
            dt_str = (post.get("datetime") or "").strip()

            if not data_post or not raw_text or not dt_str:
                continue

            if data_post in known_ids:
                stats["skipped_known"] += 1
                continue

            try:
                post_dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
                if post_dt.tzinfo is None:
                    post_dt = post_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue

            if (now - post_dt) > max_age:
                stats["skipped_age"] += 1
                continue

            clean_text = re.sub(r"[ \t]+", " ", raw_text).strip()
            if len(clean_text) < MIN_POST_TEXT_LEN:
                stats["skipped_short"] += 1
                continue

            if _is_promo_post(clean_text):
                stats["skipped_promo"] += 1
                continue

            title = _extract_tg_title(clean_text)
            employer_name = f"@{channel}"
            salary_from, salary_to, currency = extract_ru_salary_range(clean_text)
            post_url = (post.get("url") or "").strip() or f"https://t.me/{data_post}"
            categories = detect_vacancy_categories(title, clean_text)
            content_hash = compute_vacancy_content_hash(employer_name, title, clean_text)

            results.append(
                NormalizedVacancy(
                    source="tg",
                    external_id=data_post,
                    content_hash=content_hash,
                    title=title,
                    employer_id=None,
                    employer_name=employer_name,
                    salary_from=salary_from,
                    salary_to=salary_to,
                    currency=currency,
                    city_or_region="РФ / Удалённо",
                    url=post_url,
                    description_clean=clean_text,
                    categories=categories,
                    published_at=post_dt,
                )
            )

    stats["fetched_count"] = len(results)
    return results
