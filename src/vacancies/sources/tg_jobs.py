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
    strip_leading_emojis,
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

_INVISIBLE_WS_RE = re.compile(r"[\u2800\u200b\u200c\u200d\ufeff\xa0]")
_LEADING_NOISE_RE = re.compile(r"^[\s🔥⚡💼🚀✅📌📍⭐️🌟💎🎯👉👉🏻👇📢❗‼️•\-–—|/:]+")

_GENERIC_VACANCY_PREFIX_RE = re.compile(
    r"^(?:[^\wА-Яа-яЁё]*\s*)?вакансия\s*(?:[—–:-]\s*(.*))?$",
    re.IGNORECASE,
)
_LOCATION_FORMAT_TOKENS = {
    "удаленно",
    "удалённо",
    "удаленка",
    "удалёнка",
    "remote",
    "москва",
    "мск",
    "санкт-петербург",
    "санкт петербург",
    "спб",
    "питер",
    "рф",
    "россия",
    "офис",
    "гибрид",
    "онлайн",
    "мир",
    "весь мир",
    "worldwide",
    "екатеринбург",
    "екб",
    "казань",
    "новосибирск",
    "нск",
    "краснодар",
    "сочи",
    "минск",
    "беларусь",
    "казахстан",
    "алматы",
    "астана",
    "тбилиси",
    "дубай",
    "кипр",
    "европа",
    "сша",
    "полный день",
    "частичная занятость",
    "фриланс",
    "проектная работа",
    "full-time",
    "part-time",
    "fulltime",
    "parttime",
}


def _is_generic_vacancy_header(line: str) -> bool:
    """Return True for boilerplate headers like 'Вакансия — Удалённо' or 'Вакансия — Москва / Удалённо'."""
    m = _GENERIC_VACANCY_PREFIX_RE.match(line.strip())
    if not m:
        return False
    tail = (m.group(1) or "").strip()
    if not tail:
        return True
    segments = [seg.strip(" .!?,()").lower().replace("ё", "е") for seg in re.split(r"[/,|•·]+", tail)]
    non_empty = [s for s in segments if s]
    if not non_empty:
        return True
    norm_allowed = {t.replace("ё", "е") for t in _LOCATION_FORMAT_TOKENS}
    return all(seg in norm_allowed for seg in non_empty)

_RESUME_PERSON_RE = re.compile(
    r"👤\s*[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+,\s*\d{2}\s*(?:год|года|лет)\b"
)
_RESUME_MARKERS_RE = re.compile(
    r"(?:#ищуработу|#резюме|📌\s*о\s*себе|\bищу\s+работу\b)",
    re.IGNORECASE,
)

_DIGEST_TITLE_RE = re.compile(r"^вакансии\s+(?:в|по|для)\b", re.IGNORECASE)
_VACANCY_STRUCTURE_RE = re.compile(
    r"(?:обязанности|требования|условия|график|оплата|зарплата|\bзп\b|"
    r"ищем|требуется|\bвакансия\b|занятость|формат\s+работы|"
    r"от\s+\d|до\s+\d|₽|\bруб\w*)",
    re.IGNORECASE,
)

_TG_REMOTE_RE = re.compile(
    r"(?:удален|удалён|remote|из\s+дома|дистанционн|"
    r"онлайн[-\s]?формат|онлайн\s+в\s+формате|"
    r"из\s+любого\s+города|полностью\s+удален)",
    re.IGNORECASE,
)


def _extract_tg_title(text: str) -> str:
    normalized = _INVISIBLE_WS_RE.sub(" ", text or "")
    skipped_header: Optional[str] = None
    for line in normalized.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        cleaned = strip_leading_emojis(_LEADING_NOISE_RE.sub("", cleaned).strip())
        # Strip leading hashtag tokens (e.g. "#вакансия #удаленка Менеджер")
        cleaned = re.sub(r"^(?:#[\wа-яА-ЯёЁ]+\s*)+", "", cleaned).strip()
        cleaned = strip_leading_emojis(_LEADING_NOISE_RE.sub("", cleaned).strip())
        if not cleaned or cleaned.startswith("#") or not re.search(r"[a-zA-Zа-яА-ЯёЁ0-9]", cleaned):
            continue
        if _is_generic_vacancy_header(cleaned):
            if skipped_header is None:
                skipped_header = cleaned
            continue
        if len(cleaned) > MAX_TITLE_LEN:
            return cleaned[: MAX_TITLE_LEN - 3].rstrip() + "..."
        return cleaned
    fallback = skipped_header or strip_leading_emojis(re.sub(r"\s+", " ", normalized).strip())
    if len(fallback) > MAX_TITLE_LEN:
        return fallback[: MAX_TITLE_LEN - 3].rstrip() + "..."
    return fallback


def _is_promo_post(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in TG_PROMO_MARKERS)


def _is_resume_post(text: str) -> bool:
    if not text:
        return False
    return bool(_RESUME_MARKERS_RE.search(text) or _RESUME_PERSON_RE.search(text))


def _is_editorial_or_digest(text: str, title: Optional[str] = None) -> bool:
    if not text:
        return True
    resolved_title = title if title is not None else _extract_tg_title(text)
    if _DIGEST_TITLE_RE.search(resolved_title.strip()):
        return True
    lowered = text.lower()
    if (
        len(re.findall(r"\bподробнее\b", lowered)) >= 3
        or len(re.findall(r"\bзарплата\s*:", lowered)) >= 3
    ):
        return True
    if not _VACANCY_STRUCTURE_RE.search(text):
        return True
    return False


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
        "skipped_resume": 0,
        "skipped_editorial": 0,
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
            raw_text = _INVISIBLE_WS_RE.sub(" ", html.unescape(post.get("text") or "")).strip()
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

            if _is_resume_post(clean_text):
                stats["skipped_resume"] += 1
                continue

            title = _extract_tg_title(clean_text)
            if _is_editorial_or_digest(clean_text, title):
                stats["skipped_editorial"] += 1
                continue

            employer_name = f"@{channel}"
            salary_from, salary_to, currency = extract_ru_salary_range(clean_text)
            post_url = (post.get("url") or "").strip() or f"https://t.me/{data_post}"
            categories = detect_vacancy_categories(title, clean_text)
            content_hash = compute_vacancy_content_hash(employer_name, title, clean_text)

            if _TG_REMOTE_RE.search(clean_text):
                work_format_ids = ["REMOTE"]
                city_or_region = "РФ / Удалённо"
            else:
                work_format_ids = ["UNKNOWN"]
                city_or_region = "Не уточнено"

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
                    city_or_region=city_or_region,
                    url=post_url,
                    description_clean=clean_text,
                    work_format_ids=work_format_ids,
                    categories=categories,
                    published_at=post_dt,
                )
            )

    stats["fetched_count"] = len(results)
    return results
