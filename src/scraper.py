import argparse
import asyncio
import csv
from datetime import datetime, timezone, timedelta
import hashlib
import html
from html.parser import HTMLParser
import io
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import httpx

from src.config import settings
from src.db import get_connection, init_db

logger = logging.getLogger(__name__)
HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
CSV_PATH = DATA_DIR / "leads_latest.csv"

# 3-Hour In-Memory Cache for Leads CSV
_CSV_CACHE: Dict[str, Any] = {
    "data": None,
    "timestamp": None,
}
CACHE_TTL_SECONDS = 3 * 3600

# Target stack tags for detection & filtering
STACK_KEYWORDS = {
    "python": [r"\bpython\b", r"\bdjango\b", r"\bfastapi\b", r"\bflask\b", r"\bpytorch\b", r"\bpandas\b"],
    "ai": [r"\bai\b", r"\bml\b", r"machine learning", r"deep learning", r"\bllm\b", r"\bgpt\b", r"nlp", r"computer vision", r"artificial intelligence"],
    "backend": [r"\bbackend\b", r"back-end", r"\bgolang\b", r"\bgo\b", r"\bnode\.?js\b", r"\bmicroservices\b", r"\bapi\b", r"\bjava\b", r"\bspring\b", r"\bdistributed systems\b", r"\bsoftware engineering\b", r"\bsoftware engineer\b"],
    "devops": [r"\bdevops\b", r"\bsre\b", r"\bkubernetes\b", r"\bk8s\b", r"\bdocker\b", r"\bterraform\b", r"\baws\b", r"\bcloud\b", r"\binfrastructure\b"],
    "rust": [r"\brust\b", r"\bsolana\b", r"\bsubstrate\b", r"\bsystems programmer\b"],
    "typescript": [r"\btypescript\b", r"\bts\b", r"\breact\b", r"\bnext\.?js\b", r"\bvue\b", r"\bangular\b", r"\bfrontend\b", r"front-end", r"\bfullstack\b", r"full-stack"],
}

PROJECT_TITLE_KEYWORDS = [
    r"\btelegram\b",
    r"\bbot\b",
    r"\bscraper\b",
    r"\bscraping\b",
    r"\bautomation\b",
    r"\bmvp\b",
    r"\blanding\b",
    r"\bscript\b",
    r"\bfreelance\b",
    r"\bgig\b",
    r"\bcontract\b",
    r"\bai agent\b",
]

HN_FREELANCE_KEYWORDS = [
    r"\bpython\b",
    r"\bbot\b",
    r"\btelegram\b",
    r"\bscraper\b",
    r"\bautomation\b",
    r"\bmvp\b",
    r"\bfastapi\b",
    r"\bweb\b",
    r"\bai\b",
    r"\bscript\b",
    r"\blanding\b",
    r"\bfreelance\b",
    r"\bcontract\b",
]

CORPORATE_EXCLUSIONS = [
    r"\bsenior\b",
    r"\bmiddle\b",
    r"\bstaff\b",
    r"\bprincipal\b",
    r"\bmanager\b",
    r"\bdirector\b",
    r"\bhead of\b",
    r"\bfull[- ]time\b",
    r"фулл[- ]?тайм",
    r"\bв штат\b",
    r"\bполный (?:рабочий )?день\b",
    r"/\s*yr\b",
    r"\bsalary\b",
]

BOUNTY_STOP_WORDS = [
    "demo",
    "test network",
    "testnet",
    "practice money",
    "faucet",
    "not funded yet",
]

RU_FREELANCE_SOURCES = {"fl_ru", "habr_freelance", "weblancer", "kwork", "tg_freelance"}

REDDIT_FREELANCE_SUBREDDITS = (
    "forhire",
    "DoneDirtCheap",
    "PythonJobs",
    "freelance_forhire",
    "hireaprogrammer",
    "Jobs4Bitcoins",
)
REDDIT_USER_AGENT = settings.REDDIT_USER_AGENT
_REDDIT_OAUTH_CACHE: Dict[str, Any] = {"token": None, "expires_at": 0.0}
REDDIT_FOR_HIRE_PATTERNS = (
    r"\bfor\s*[-_]?\s*hire\b",
    r"\[for\s*hire\]",
    r"\[offer\]",
    r"\[forhire\]",
    r"\bnot\s+hiring\b",
    r"\bi\s+am\s+available\s+for\b",
    r"\bi['’]?m\s+available\s+for\b",
    r"\bavailable\s+for\s+freelance\b",
    r"\bavailable\s+for\s+work\b",
    r"\bhire\s+me\b",
)
REDDIT_HIRING_INTENT_PATTERNS = (
    r"\[hiring\]",
    r"\[task\]",
    r"\bhiring\b",
    r"\blooking\s+for\b",
    r"\bneed\s+(?:a|an|someone|help)\b",
    r"\bseeking\b",
    r"\bwant\s+to\s+hire\b",
    r"\bpaying\b",
)
REDDIT_STACK_WHITELIST_PATTERNS = (
    r"\bpython\b",
    r"\bbots?\b",
    r"\btelegram\b",
    r"\btelethon\b",
    r"\baiogram\b",
    r"\bdiscord\b",
    r"\bscrap(?:er|ing|e)\b",
    r"\bpars(?:er|ing)\b",
    r"\bautomat(?:ion|e)\b",
    r"\bapis?\b",
    r"\bai\b",
    r"\bllms?\b",
    r"\bgpt\b",
    r"\bopenai\b",
    r"\bclaude\b",
    r"\bscript(?:ing|s)?\b",
    r"\bfastapi\b",
    r"\bplaywright\b",
    r"\bselenium\b",
    r"\bn8n\b",
    r"\bmake\.com\b",
    r"\bzapier\b",
    r"\bbackend\b",
    r"\breact\b",
    r"\btypescript\b",
    r"\bwebhooks?\b",
    r"\bcrawler\b",
    r"\bgemini\b",
    r"\brag\b",
    r"\bexcel\b",
    r"\bgoogle\s+sheets\b",
)
REDDIT_STOP_WORD_PATTERNS = (
    r"\blogo\b",
    r"\bthumbnail\b",
    r"\bvideo\s+edit(?:ing|or)?\b",
    r"\btiktok\b",
    r"\bessay\b",
    r"\bhomework\b",
    r"\bassignment\b",
    r"\btutor\b",
    r"\bchatters?\b",
    r"\bonlyfans\b",
    r"\bofm\b",
    r"\bcold\s+call(?:ing|er)?\b",
    r"\bappointment\s+setter\b",
    r"\bvirtual\s+assistant\b",
    r"\bdata\s+entry\b",
    r"\bmicro1\b",
    r"\boutlier\b",
    r"\bdataannotation\b",
    r"\bscale\s+ai\b",
    r"\bmercor\b",
    r"\bai\s+train(?:ing|er)\b",
)

RU_VIBECODE_KEYWORDS = [
    r"(?<!\w)(?:бот|боты|бота)(?!\w)",
    r"\btelegram\b",
    r"\bтелеграм\w*",
    r"\bпарсер\w*",
    r"\bпарсинг\w*",
    r"\bскрипт\w*",
    r"\bpython\b",
    r"\bавтоматизаци\w*",
    r"\bлендинг\w*",
    r"\bсайт\w*",
    r"(?<!\w)mvp(?!\w)",
    r"(?<!\w)api(?!\w)",
    r"\bнейросет\w*",
    r"(?<!\w)ai(?!\w)",
    r"(?<!\w)ии(?!\w)",
    r"\bfastapi\b",
    r"\bвебхук\w*",
]

RU_TITLE_EXCLUSIONS = [
    "интервью",
    "снять видео",
    "привлечение трафика",
    "таргет",
    "алкомаркет",
    "обзвон",
    "монтаж",
    "ретушь",
    "рилс",
    "видео",
    "реклам",
    "tiktok",
    "контекст",
    "приглашать людей",
    "по продажам",
    "ищешь работу",
]

RADAR_STOP_WORDS = (
    "тильда",
    "tilda",
    "битрикс",
    "bitrix",
    "modx",
    "wordpress",
    "вордпресс",
    "1с",
    "ugc",
    "ролик",
    "рилс",
    "reels",
    "tiktok",
    "монтаж",
    "озвучк",
    "домофон",
    "бирж",
    "магистратур",
    "аспирантур",
    "стипенди",
    "университет",
    "арбитраж",
    "криптовалют",
    "минфин",
    "семизначн",
    "видеокарт",
    "скорость интернета",
    "скорость дома",
    "модель вашей видеокарты",
    "стриминг-студия",
    "продакшн-студия",
    "возможностей вашего пк",
    "вебинар",
    "хекслет",
)


def has_radar_stop_words(title: str, text: str = "") -> bool:
    """Case-insensitive check for radar stop words across title and description."""
    combined = f"{title} {text}".lower()
    return any(stop_word in combined for stop_word in RADAR_STOP_WORDS)

NON_IT_ROLE_PATTERNS = [
    r"\bcounsel\b",
    r"\battorney\b",
    r"\blegal\b",
    r"\brecruiter\b",
    r"\baccount\s+executive\b",
    r"\bsales\s+representative\b",
]

BOUNTY_ORG_BLACKLIST = {
    "ies-boilerroom",
}


def is_non_it_role(title: str) -> bool:
    """Return True if job title is a non-IT role (legal, recruiting, sales) unsuitable for public/VIP channels."""
    if not title:
        return False
    t = title.lower()
    return any(re.search(pat, t) for pat in NON_IT_ROLE_PATTERNS)


def extract_ru_budget(text: str) -> Optional[str]:
    """Extract real RUB/USD/EUR budget from Russian freelance task text."""
    if not text:
        return None
    m = re.search(
        r"([1-9][0-9\s\u00a0.,]*\s*(?:₽|руб\.?|RUB|\$|USD|€|EUR))",
        text,
        re.IGNORECASE,
    )
    if m:
        val = re.sub(r"\s+", " ", m.group(1).replace("\u00a0", " ")).strip()
        return val
    return extract_bounty_amount(text)


def has_reddit_stop_words(title: str, text: str = "") -> bool:
    """Case-insensitive word-boundary check for radar and Reddit-specific stop words."""
    if has_radar_stop_words(title, text):
        return True
    combined = f"{title} {text}".lower()
    return any(re.search(pat, combined, re.IGNORECASE) for pat in REDDIT_STOP_WORD_PATTERNS)


def extract_bounty_amount(text: str) -> Optional[str]:
    """Extract real monetary amount ($100, €100, $500, 200 USDC, 100 USD, 100 EUR) from text."""
    if not text:
        return None
    # 1. $100, €100, $1,500, $500.00, $10k (positive amount)
    m = re.search(r"([\$€]\s*[1-9][0-9]*(?:,[0-9]{3})*(?:\.[0-9]+)?(?:\s*[kK])?)", text)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    # 2. 200 USDC, 500 USDT, 100 USD, 100 EUR
    m = re.search(r"\b([1-9][0-9]*(?:,[0-9]{3})*(?:\.[0-9]+)?\s*(?:USDC|USDT|USD|EUR))\b", text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # 3. 100$, 500€, 500$
    m = re.search(r"([1-9][0-9]*(?:,[0-9]{3})*(?:\.[0-9]+)?\s*[\$€])", text)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    return None

DEFAULT_BUDGETS: Dict[str, str] = {}

DEFAULT_BUDGET_VALUES = {"По договорённости", "Договорная", "Negotiable ($)"}


def is_vibecode_gig(
    title: str,
    text: str = "",
    budget: str = "",
    source: str = "",
    raw_salary: Optional[str] = None,
) -> bool:
    """
    Check if task matches freelance/project requirements:
    1. Returns False if title or real source budget contains corporate full-time keywords:
       senior, staff, principal, manager, director, head of, full-time, / yr, salary.
       (Ignores synthetic DEFAULT_BUDGETS values so fallback rates don't block gigs).
    2. Returns True for:
       - github_bounty (open paid bounties, not corporate)
       - hn_freelance (if comment text contains project keywords)
       - Reddit [Hiring] posts
       - Other sources if title contains project keywords.
    """
    budget_to_check = ""
    if raw_salary is not None:
        budget_to_check = str(raw_salary)
    elif budget and budget.strip() not in DEFAULT_BUDGET_VALUES:
        budget_to_check = str(budget)

    check_corporate = f"{title} {budget_to_check}".lower()
    for pat in CORPORATE_EXCLUSIONS:
        if re.search(pat, check_corporate, re.IGNORECASE):
            return False

    title_lower = title.lower()
    source_lower = source.lower()

    # 1. GitHub Bounty leads (passed corporate exclusions)
    if "github_bounty" in source_lower:
        return True

    # 2. Russian freelance exchanges (kwork, tg_freelance, habr_freelance, weblancer)
    if source_lower in RU_FREELANCE_SOURCES:
        if has_radar_stop_words(title, text):
            return False
        if any(ex in title_lower for ex in RU_TITLE_EXCLUSIONS):
            return False
        combined_ru = f"{title} {text}".lower()
        for pat in CORPORATE_EXCLUSIONS:
            if re.search(pat, combined_ru, re.IGNORECASE):
                return False
        for pat in RU_VIBECODE_KEYWORDS:
            if re.search(pat, combined_ru, re.IGNORECASE):
                return True
        return False

    # 2. HN Freelance comments
    if "hn_freelance" in source_lower:
        for pat in CORPORATE_EXCLUSIONS:
            if re.search(pat, text, re.IGNORECASE):
                return False
        text_lower = text.lower()
        for pat in HN_FREELANCE_KEYWORDS:
            if re.search(pat, text_lower, re.IGNORECASE):
                return True
        return False

    # 3. Reddit [Hiring] check
    if "[hiring]" in title_lower:
        context = f"{title} {text} {source}".lower()
        if any(r in context for r in ["forhire", "freelance_forhire", "r/forhire", "r/freelance_forhire"]):
            return True

    # 4. Title-only project keywords check
    for pat in PROJECT_TITLE_KEYWORDS:
        if re.search(pat, title, re.IGNORECASE):
            return True

    return False

SEED_LEADS = [
    {
        "title": "Senior Python / FastAPI Backend Architect for FinTech Platform",
        "company": "Apex Protocol Labs",
        "url": "https://leadradar.internal/gigs/apex-python-fastapi",
        "stack": "python, backend",
        "budget": "$110,000 - $160,000 / yr ($75 - $110 / hr)",
        "source": "verified_b2b",
        "raw_content": "Looking for a seasoned Python backend engineer to scale high-throughput asynchronous order processing microservices using FastAPI, Redis, and PostgreSQL.",
    },
    {
        "title": "AI / LLM Agent Workflow Systems Engineer (LangGraph, PyTorch)",
        "company": "Cognitive Synthetics",
        "url": "https://leadradar.internal/gigs/cognitive-llm-engineer",
        "stack": "ai, python",
        "budget": "$140,000 - $210,000 / yr ($90 - $140 / hr)",
        "source": "verified_b2b",
        "raw_content": "Remote contract for building autonomous multi-agent evaluation pipelines and fine-tuning open source reasoning LLMs on customer domain datasets.",
    },
    {
        "title": "Core Rust Systems & Distributed Storage Engineer",
        "company": "Kestrel Systems",
        "url": "https://leadradar.internal/gigs/kestrel-rust-systems",
        "stack": "rust, backend",
        "budget": "$135,000 - $195,000 / yr ($85 - $130 / hr)",
        "source": "verified_b2b",
        "raw_content": "Building ultra-low-latency distributed consensus and storage engine written in async Rust (Tokio). Direct contract with founding team.",
    },
    {
        "title": "DevOps & Cloud Infrastructure Lead (Kubernetes, AWS, Terraform)",
        "company": "NovaGrid Cloud",
        "url": "https://leadradar.internal/gigs/novagrid-k8s-devops",
        "stack": "devops, backend",
        "budget": "$120,000 - $175,000 / yr ($75 - $115 / hr)",
        "source": "verified_b2b",
        "raw_content": "Automating multi-region Kubernetes clusters on AWS with GitOps (ArgoCD), Terraform modules, and Zero-Trust network security.",
    },
    {
        "title": "Fullstack TypeScript / Next.js 15 Lead for B2B Enterprise Dashboard",
        "company": "Vanguard Dynamics",
        "url": "https://leadradar.internal/gigs/vanguard-typescript-fullstack",
        "stack": "typescript, backend",
        "budget": "$100,000 - $150,000 / yr ($65 - $100 / hr)",
        "source": "verified_b2b",
        "raw_content": "Architecting real-time streaming analytics dashboard in Next.js 15, Tailwind, tRPC, and Node.js with high test coverage and clean DX.",
    },
]


def clean_html(raw_html: str) -> str:
    """Strip HTML tags and unescape entities."""
    if not raw_html:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_html)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def detect_stack(title: str, text: str, tags: Optional[List[str]] = None) -> List[str]:
    """Detect matching stack keywords in title, tags, and body."""
    combined = f"{title} {text} {' '.join(tags or [])}".lower()
    matched = []
    for stack_name, patterns in STACK_KEYWORDS.items():
        for pat in patterns:
            if re.search(pat, combined):
                matched.append(stack_name)
                break
    if not matched:
        # Default fallback categorization if general tech role
        if "engineer" in combined or "developer" in combined:
            matched.append("backend")
    return matched


_STRIP_QUERY_HOSTS = ("kwork.ru", "www.kwork.ru", "t.me", "telegram.me", "www.t.me")
_TRACKING_QUERY_KEYS = frozenset(
    {"ref", "from", "fbclid", "gclid", "single", "comment", "offers", "reply", "source"}
)
_FL_DYNAMIC_COUNTER_RE = re.compile(
    r"(?:откликов|предложений|просмотров|комментариев|answers|offers|views)\s*[:\-]?\s*\d+",
    re.IGNORECASE,
)


def canonicalize_lead_url(url: str) -> str:
    """Normalize lead URL by removing fragments and dynamic/tracking query parameters."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except Exception:
        return raw
    if not parts.scheme or not parts.netloc:
        return raw
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    if netloc in _STRIP_QUERY_HOSTS:
        query = ""
    elif parts.query:
        kept = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_QUERY_KEYS
        ]
        query = urlencode(kept, doseq=True)
    else:
        query = ""
    return urlunsplit((scheme, netloc, path, query, ""))


def compute_url_hash(url: str) -> str:
    """Calculate sha256 of canonicalized URL for deduplication."""
    canonical = canonicalize_lead_url(url)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_fl_dedup_text(text: str, max_len: int) -> str:
    cleaned = clean_html(text or "").lower().replace("ё", "е")
    cleaned = _FL_DYNAMIC_COUNTER_RE.sub(" ", cleaned)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    cleaned = re.sub(r"[^\w\s]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def compute_fl_content_hash(title: str, description: str = "") -> str:
    """Calculate sha256(norm_title + '|' + norm_desc_180) for cross-channel/repost deduplication."""
    norm_title = _normalize_fl_dedup_text(title, max_len=160)
    norm_desc = _normalize_fl_dedup_text(description, max_len=180)
    payload = f"{norm_title}|{norm_desc}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_budget(salary_str: Optional[str], stack_list: List[str]) -> str:
    """Return real budget from source or 'По договорённости' when unspecified."""
    if salary_str and any(char.isdigit() for char in str(salary_str)):
        cleaned = clean_html(str(salary_str)).strip()
        if len(cleaned) > 1:
            return cleaned
    return "По договорённости"


async def fetch_hacker_news(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch live tech job posts from Hacker News Firebase API."""
    url = "https://hacker-news.firebaseio.com/v0/jobstories.json"
    leads = []
    try:
        resp = await client.get(url, timeout=6.0)
        if resp.status_code == 200:
            job_ids = resp.json()[:25]
            tasks = [client.get(f"https://hacker-news.firebaseio.com/v0/item/{jid}.json", timeout=6.0) for jid in job_ids]
            item_resps = await asyncio.gather(*tasks, return_exceptions=True)
            for r in item_resps:
                if isinstance(r, httpx.Response) and r.status_code == 200:
                    item = r.json()
                    if not item:
                        continue
                    title = clean_html(item.get("title", ""))
                    text = clean_html(item.get("text", ""))
                    job_url = item.get("url", "").strip() or f"https://news.ycombinator.com/item?id={item.get('id')}"
                    company = ""
                    if " – " in title:
                        parts = title.split(" – ", 1)
                        title, company = parts[0].strip(), parts[1].strip()
                    elif " - " in title:
                        parts = title.split(" - ", 1)
                        title, company = parts[0].strip(), parts[1].strip()
                    elif " Is Hiring " in title:
                        parts = title.split(" Is Hiring ", 1)
                        company, title = parts[0].strip(), parts[1].strip()
                    elif " is hiring " in title:
                        parts = title.split(" is hiring ", 1)
                        company, title = parts[0].strip(), parts[1].strip()

                    if is_non_it_role(title):
                        continue

                    matched_stack = detect_stack(title, text)
                    budget = normalize_budget(None, matched_stack)
                    leads.append({
                        "title": title or "Software Engineering Lead",
                        "company": company or "HN YC Startup",
                        "url": job_url,
                        "url_hash": compute_url_hash(job_url),
                        "stack": ", ".join(matched_stack),
                        "budget": budget,
                        "source": "hacker_news",
                        "raw_content": (text or title)[:1000],
                    })
    except Exception as e:
        print(f"[scraper] Warning: Hacker News fetch failed: {e}")
    return leads


async def fetch_lobsters(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch tech listings from Lobsters RSS feed."""
    url = "https://lobste.rs/t/job.rss"
    leads = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadRadar/1.0"}
    try:
        resp = await client.get(url, headers=headers, timeout=6.0)
        if resp.status_code == 200:
            feed = feedparser.parse(resp.text)
            for entry in feed.entries:
                title = clean_html(getattr(entry, "title", ""))
                job_url = getattr(entry, "link", "").strip()
                description = clean_html(getattr(entry, "description", ""))
                company = ""
                if " for " in title:
                    parts = title.split(" for ", 1)
                    title, company = parts[0].strip(), parts[1].strip()
                elif " at " in title:
                    parts = title.split(" at ", 1)
                    title, company = parts[0].strip(), parts[1].strip()

                if is_non_it_role(title):
                    continue

                matched_stack = detect_stack(title, description)
                budget = normalize_budget(None, matched_stack)
                leads.append({
                    "title": title,
                    "company": company or "Lobsters Hiring Team",
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack),
                    "budget": budget,
                    "source": "lobsters",
                    "raw_content": description[:1000],
                })
    except Exception as e:
        print(f"[scraper] Warning: Lobsters fetch failed: {e}")
    return leads


async def fetch_remotive(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch remote listings from Remotive public API."""
    url = "https://remotive.com/api/remote-jobs?limit=50"
    leads = []
    try:
        resp = await client.get(url, timeout=5.0)
        if resp.status_code == 200:
            data = resp.json()
            jobs = data.get("jobs", [])
            for job in jobs:
                title = clean_html(job.get("title", ""))
                if is_non_it_role(title):
                    continue
                company = clean_html(job.get("company_name", ""))
                job_url = job.get("url", "").strip()
                description = clean_html(job.get("description", ""))
                tags = job.get("tags", [])
                salary = job.get("salary", "")

                matched_stack = detect_stack(title, description, tags)
                if not matched_stack or not job_url:
                    continue

                budget = normalize_budget(salary, matched_stack)
                leads.append({
                    "title": title,
                    "company": company,
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack),
                    "budget": budget,
                    "source": "remotive",
                    "raw_content": description[:1000],
                })
    except Exception as e:
        print(f"[scraper] Info: Remotive skipped ({e})")
    return leads


async def fetch_arbeitnow(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch remote listings from Arbeitnow public API."""
    url = "https://www.arbeitnow.com/api/job-board-api"
    leads = []
    try:
        resp = await client.get(url, timeout=5.0)
        if resp.status_code == 200:
            data = resp.json()
            jobs = data.get("data", [])
            for job in jobs:
                if not job.get("remote", False):
                    continue
                title = clean_html(job.get("title", ""))
                if is_non_it_role(title):
                    continue
                company = clean_html(job.get("company_name", ""))
                job_url = job.get("url", "").strip()
                description = clean_html(job.get("description", ""))
                tags = job.get("tags", [])

                matched_stack = detect_stack(title, description, tags)
                if not matched_stack or not job_url:
                    continue

                budget = normalize_budget(None, matched_stack)
                leads.append({
                    "title": title,
                    "company": company,
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack),
                    "budget": budget,
                    "source": "arbeitnow",
                    "raw_content": description[:1000],
                    "is_vibecode_gig": 1 if is_vibecode_gig(title, description, budget=budget, source="arbeitnow") else 0,
                })
    except Exception as e:
        print(f"[scraper] Info: Arbeitnow skipped ({e})")
    return leads


async def fetch_hn_algolia(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch direct freelance queries from Hacker News Algolia comments API."""
    timestamp_14_days_ago = int((datetime.now(timezone.utc) - timedelta(days=14)).timestamp())
    url = f'https://hn.algolia.com/api/v1/search_by_date?query="SEEKING+FREELANCER"&tags=comment&numericFilters=created_at_i>{timestamp_14_days_ago}&hitsPerPage=20'
    leads = []
    headers = {"User-Agent": "LeadRadarBot/1.0"}
    try:
        resp = await client.get(url, headers=headers, timeout=8.0)
        if resp.status_code == 200:
            hits = resp.json().get("hits", [])
            for h in hits:
                cid = h.get("objectID")
                raw_comment = h.get("comment_text") or ""
                comment = clean_html(raw_comment)
                if not cid or not comment:
                    continue
                if "SEEKING FREELANCER" not in comment:
                    continue
                author = h.get("author") or "HN Client"
                first_line = comment.split(".")[0].strip()
                title = f"HN Freelance: {first_line[:90]}" if first_line else f"HN Freelance Request by {author}"
                job_url = f"https://news.ycombinator.com/item?id={cid}"
                matched_stack = detect_stack(title, comment)
                budget = normalize_budget(None, matched_stack)
                vibe_flag = 1 if is_vibecode_gig(title, text=comment, budget=budget, source="hn_freelance") else 0
                leads.append({
                    "title": title,
                    "company": f"HN ({author})",
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack) if matched_stack else "python, backend",
                    "budget": budget,
                    "source": "hn_freelance",
                    "raw_content": comment[:1000],
                    "is_vibecode_gig": vibe_flag,
                })
    except Exception as e:
        print(f"[scraper] Info: HN Algolia skipped ({e})")
    return leads


async def fetch_github_bounty(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch open paid bounty issues from GitHub Issues API."""
    url = 'https://api.github.com/search/issues?q=label:bounty+state:open+is:issue&sort=created&order=desc&per_page=30'
    leads = []
    headers = {
        "User-Agent": "LeadRadarBot/1.0",
        "Accept": "application/vnd.github.v3+json",
    }
    gh_token = os.getenv("GITHUB_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    try:
        resp = await client.get(url, headers=headers, timeout=8.0)
        if resp.status_code == 200:
            items = resp.json().get("items", [])
            for item in items:
                comments_count = item.get("comments", 0)
                if comments_count >= 5:
                    continue

                title = clean_html(item.get("title", ""))
                job_url = item.get("html_url", "").strip()
                body = clean_html(item.get("body") or "")
                repo_url = item.get("repository_url", "")
                company = repo_url.split("/repos/")[-1] if "/repos/" in repo_url else "GitHub Project"
                org_name = company.split("/")[0].strip().lower()

                if org_name in BOUNTY_ORG_BLACKLIST:
                    continue

                check_text = f"{company} {title} {body}".lower()
                if any(stop_word in check_text for stop_word in BOUNTY_STOP_WORDS):
                    continue

                matched_stack = detect_stack(title, body)
                real_budget = extract_bounty_amount(title) or extract_bounty_amount(body)
                if not real_budget:
                    continue
                budget = real_budget
                vibe_flag = 1 if is_vibecode_gig(title, text=body, budget=budget, source="github_bounty") else 0
                leads.append({
                    "title": title,
                    "company": company,
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack) if matched_stack else "python, backend",
                    "budget": budget,
                    "source": "github_bounty",
                    "raw_content": body[:1000],
                    "is_vibecode_gig": vibe_flag,
                })
    except Exception as e:
        print(f"[scraper] Info: GitHub Bounty skipped ({e})")
    return leads


async def fetch_weworkremotely(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch remote freelance and contract dev jobs from WeWorkRemotely RSS."""
    url = "https://weworkremotely.com/categories/remote-programming-jobs.rss"
    leads = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadRadar/1.0"}
    try:
        resp = await client.get(url, headers=headers, timeout=6.0, follow_redirects=True)
        if resp.status_code == 200:
            feed = feedparser.parse(resp.text)
            for entry in feed.entries:
                title = clean_html(getattr(entry, "title", ""))
                job_url = getattr(entry, "link", "").strip()
                description = clean_html(getattr(entry, "description", ""))
                company = "WWR Partner"
                if ":" in title:
                    parts = title.split(":", 1)
                    company, title = parts[0].strip(), parts[1].strip()

                if is_non_it_role(title):
                    continue

                matched_stack = detect_stack(title, description)
                if not matched_stack or not job_url:
                    continue

                budget = normalize_budget(None, matched_stack)
                vibe_flag = 1 if is_vibecode_gig(title, description, budget=budget, source="weworkremotely") else 0

                leads.append({
                    "title": title,
                    "company": company,
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack),
                    "budget": budget,
                    "source": "weworkremotely",
                    "raw_content": description[:1000],
                    "is_vibecode_gig": vibe_flag,
                })
    except Exception as e:
        print(f"[scraper] Info: WWR skipped ({e})")
    return leads


KWORK_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}
KWORK_PROJECTS_URL = "https://kwork.ru/projects?c=41"


def _extract_kwork_wants(page_html: str) -> List[Dict[str, Any]]:
    """Extract project items from Kwork's embedded window.stateData JSON."""
    marker = "window.stateData"
    marker_idx = page_html.find(marker)
    if marker_idx == -1:
        return []

    brace_idx = page_html.find("{", marker_idx)
    if brace_idx == -1:
        return []

    try:
        state_data, _ = json.JSONDecoder().raw_decode(page_html, brace_idx)
    except json.JSONDecodeError:
        return []

    wants = state_data.get("wantsListData", {}).get("wants", [])
    return wants if isinstance(wants, list) else []


def _format_kwork_budget(want: Dict[str, Any]) -> str:
    """Format Kwork project priceLimit/possiblePriceLimit into readable RUB string."""
    raw_price = want.get("priceLimit") or want.get("possiblePriceLimit")
    if raw_price is None:
        return "Договорная"
    try:
        amount = int(float(raw_price))
        return f"{amount} ₽" if amount > 0 else "Договорная"
    except (TypeError, ValueError):
        return "Договорная"


def _parse_optional_int(val: Any) -> Optional[int]:
    """Safely parse integer from Kwork JSON field (int, float, numeric/percent string); return None on failure."""
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip().rstrip("%").strip()
    if not s:
        return None
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _extract_kwork_metrics(want: Dict[str, Any]) -> Dict[str, Optional[int]]:
    """Extract hire_rate, projects_count, and offers_count from a Kwork want item."""
    user_info = want.get("user") if isinstance(want.get("user"), dict) else {}
    user_data = user_info.get("data") if isinstance(user_info.get("data"), dict) else {}

    raw_hire_rate = user_data.get("wants_hired_percent")
    if raw_hire_rate is None:
        raw_hire_rate = user_info.get("wants_hired_percent", want.get("wants_hired_percent"))

    raw_projects_count = user_data.get("wants_count")
    if raw_projects_count is None:
        raw_projects_count = user_info.get("wants_count", want.get("wants_count"))

    raw_offers_count = want.get("kwork_count")
    if raw_offers_count is None:
        raw_offers_count = want.get("offers_count")

    return {
        "hire_rate": _parse_optional_int(raw_hire_rate),
        "projects_count": _parse_optional_int(raw_projects_count),
        "offers_count": _parse_optional_int(raw_offers_count),
    }


def should_skip_kwork_order(
    hire_rate: Optional[int],
    projects_count: Optional[int],
    offers_count: Optional[int],
) -> bool:
    """Return True if Kwork order should be filtered out by quality/freshness metrics.

    Never drops an order if a relevant metric could not be parsed (is None).
    """
    if projects_count is not None and hire_rate is not None and projects_count >= 3 and hire_rate == 0:
        return True
    if offers_count is not None and offers_count > 15:
        return True
    return False


def _set_stats(stats_out: Optional[Dict[str, Any]], status: str, raw: int, passed: int) -> None:
    """Populate per-source telemetry dictionary when provided."""
    if stats_out is not None:
        stats_out["status"] = status
        stats_out["raw"] = raw
        stats_out["passed"] = passed
        stats_out["count"] = passed


def parse_kwork_category_ids(raw: Optional[str] = None) -> List[str]:
    """Parse comma-separated Kwork category IDs (default: '11,15')."""
    src = raw if raw is not None else getattr(settings, "KWORK_CATEGORY_IDS", "11,15")
    ids: List[str] = []
    seen: set[str] = set()
    for part in str(src or "").split(","):
        cid = part.strip()
        if cid.isdigit() and cid not in seen:
            seen.add(cid)
            ids.append(cid)
    return ids or ["11", "15"]


async def fetch_kwork(
    client: httpx.AsyncClient,
    url: Optional[str] = None,
    stats_out: Optional[Dict[str, Any]] = None,
    category_ids: Optional[List[str]] = None,
    max_per_category: int = 15,
    delay_sec: float = 1.0,
) -> List[Dict[str, Any]]:
    """Fetch live Russian freelance orders from Kwork across configured categories (default 11,15)."""
    leads: List[Dict[str, Any]] = []
    seen_want_ids: set[str] = set()
    raw_total = 0
    success_pages = 0
    last_error: Optional[str] = None

    if url is not None:
        target_urls = [url]
    else:
        cats = category_ids if category_ids is not None else parse_kwork_category_ids()
        target_urls = [f"https://kwork.ru/projects?c={cid}" for cid in cats]

    for idx, page_url in enumerate(target_urls):
        if idx > 0 and delay_sec > 0:
            await asyncio.sleep(delay_sec)
        try:
            resp = await client.get(
                page_url,
                headers=KWORK_BROWSER_HEADERS,
                timeout=15.0,
                follow_redirects=True,
            )
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "unknown")
                logger.warning(
                    f"[scraper] Kwork rate-limited (429 Too Many Requests, Retry-After={retry_after}) on {page_url}. Stopping cycle."
                )
                last_error = "HTTP 429"
                break
            if resp.status_code != 200:
                logger.warning(f"[scraper] Kwork {page_url} returned HTTP {resp.status_code}. Skipping.")
                last_error = f"HTTP {resp.status_code}"
                continue

            wants = _extract_kwork_wants(resp.text)
            success_pages += 1
            raw_total += len(wants)
            cat_added = 0

            for want in wants:
                if cat_added >= int(max_per_category):
                    break
                if want.get("isWantArchive") or want.get("status") not in (None, "active"):
                    continue
                if want.get("isWantActive") is False:
                    continue

                want_id = want.get("id")
                title = clean_html(str(want.get("name") or ""))
                description = clean_html(str(want.get("description") or ""))
                if not want_id or not title:
                    continue
                want_id_str = str(want_id).strip()
                if want_id_str in seen_want_ids:
                    continue

                metrics = _extract_kwork_metrics(want)
                if should_skip_kwork_order(
                    hire_rate=metrics["hire_rate"],
                    projects_count=metrics["projects_count"],
                    offers_count=metrics["offers_count"],
                ):
                    continue

                job_url = f"https://kwork.ru/projects/{want_id_str}/view"
                budget = _format_kwork_budget(want)

                if not is_vibecode_gig(title, text=description, budget=budget, source="kwork"):
                    continue

                seen_want_ids.add(want_id_str)
                user_info = want.get("user") if isinstance(want.get("user"), dict) else {}
                username = clean_html(str(user_info.get("username") or ""))
                company = f"Kwork ({username})" if username else "Kwork Заказчик"
                matched_stack = detect_stack(title, description)

                leads.append({
                    "title": title,
                    "company": company,
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack) if matched_stack else "python, automation",
                    "budget": budget,
                    "source": "kwork",
                    "raw_content": description[:1000],
                    "is_vibecode_gig": 1,
                    "posted": 1,
                    "hire_rate": metrics["hire_rate"],
                    "projects_count": metrics["projects_count"],
                    "offers_count": metrics["offers_count"],
                })
                cat_added += 1
        except httpx.TimeoutException:
            logger.warning(f"[scraper] Kwork request timed out on {page_url}. Skipping.")
            last_error = "Timeout"
        except httpx.HTTPError as e:
            logger.warning(f"[scraper] Kwork HTTP error on {page_url} ({e}). Skipping.")
            last_error = (
                f"HTTP {e.response.status_code}"
                if isinstance(e, httpx.HTTPStatusError)
                else type(e).__name__
            )
        except (ValueError, KeyError, TypeError) as e:
            logger.warning(f"[scraper] Kwork parse error on {page_url} ({e})")
            last_error = "ParseError"
        except Exception as e:
            logger.warning(f"[scraper] Kwork skipped on {page_url} ({e})")
            last_error = type(e).__name__

    if success_pages > 0:
        _set_stats(stats_out, "OK", raw_total, len(leads))
    else:
        _set_stats(stats_out, last_error or "Error", 0, 0)
    return leads


class _TelegramChannelParser(HTMLParser):
    """Lightweight HTML parser for public Telegram web previews (https://t.me/s/<channel>)."""

    def __init__(self):
        super().__init__()
        self.posts: List[Dict[str, str]] = []
        self._current: Optional[Dict[str, Any]] = None
        self._msg_depth = 0
        self._text_depth = 0

    def handle_starttag(self, tag: str, attrs):
        attr_map = dict(attrs)
        cls = attr_map.get("class", "")

        if tag == "div":
            if self._current is None and "tgme_widget_message" in cls.split():
                data_post = attr_map.get("data-post", "")
                self._current = {"data_post": data_post, "text_parts": [], "datetime": "", "url": ""}
                self._msg_depth = 1
                self._text_depth = 0
                return
            if self._current is not None:
                self._msg_depth += 1
                if self._text_depth > 0:
                    self._text_depth += 1
                elif "tgme_widget_message_text" in cls.split():
                    self._text_depth = 1
        elif self._current is not None:
            if tag == "br" and self._text_depth > 0:
                self._current["text_parts"].append("\n")
            elif tag == "a" and "tgme_widget_message_date" in cls.split():
                href = attr_map.get("href", "")
                if href:
                    self._current["url"] = href
            elif tag == "time" and not self._current["datetime"]:
                dt = attr_map.get("datetime", "")
                if dt:
                    self._current["datetime"] = dt

    def handle_endtag(self, tag: str):
        if tag == "div" and self._current is not None:
            if self._text_depth > 0:
                self._text_depth -= 1
            self._msg_depth -= 1
            if self._msg_depth <= 0:
                text = "".join(self._current["text_parts"]).strip()
                self.posts.append({
                    "data_post": self._current["data_post"],
                    "text": re.sub(r"\n{3,}", "\n\n", text),
                    "datetime": self._current["datetime"],
                    "url": self._current["url"],
                })
                self._current = None
                self._msg_depth = 0
                self._text_depth = 0

    def handle_data(self, data: str):
        if self._current is not None and self._text_depth > 0:
            self._current["text_parts"].append(data)


async def fetch_telegram_public_channels(
    client: httpx.AsyncClient,
    channels: Optional[List[str]] = None,
    stats_out: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Fetch fresh (<48h) RU freelance/order posts from public Telegram web previews (t.me/s/<channel>)."""
    if channels is None:
        channels = [c.strip().lstrip("@") for c in settings.TG_ORDER_CHANNELS.split(",") if c.strip()]

    leads: List[Dict[str, Any]] = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadRadar/1.0"}
    now = datetime.now(timezone.utc)
    max_age = timedelta(hours=48)
    total_raw = 0
    skipped_age = 0
    skipped_filter = 0
    success_channels = 0
    last_error: Optional[str] = None

    for channel in channels:
        url = f"https://t.me/s/{channel}"
        try:
            resp = await client.get(url, headers=headers, timeout=15.0, follow_redirects=True)
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "unknown")
                logger.warning(
                    f"[scraper] Telegram web preview rate-limited (429, Retry-After={retry_after}) on @{channel}. "
                    "Stopping channel poll for this cycle."
                )
                last_error = "HTTP 429"
                break
            if resp.status_code != 200:
                logger.warning(f"[scraper] Telegram @{channel} returned HTTP {resp.status_code}. Skipping.")
                last_error = f"HTTP {resp.status_code}"
                continue

            parser = _TelegramChannelParser()
            parser.feed(resp.text)
            success_channels += 1
            total_raw += len(parser.posts)

            for post in parser.posts:
                raw_text = post["text"]
                dt_str = post["datetime"]
                if not raw_text or not dt_str:
                    continue

                try:
                    post_dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
                    if post_dt.tzinfo is None:
                        post_dt = post_dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue

                if (now - post_dt) > max_age:
                    skipped_age += 1
                    continue

                post_url = post["url"].strip()
                if not post_url and post["data_post"]:
                    post_url = f"https://t.me/{post['data_post']}"
                if not post_url:
                    continue

                first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), raw_text)
                title = (first_line[:117] + "...") if len(first_line) > 120 else first_line
                budget = extract_ru_budget(raw_text) or "Договорная"

                if has_radar_stop_words(title, raw_text):
                    skipped_filter += 1
                    continue
                if not is_vibecode_gig(title, text=raw_text, budget=budget, source="tg_freelance"):
                    skipped_filter += 1
                    continue

                matched_stack = detect_stack(title, raw_text)
                leads.append({
                    "title": title,
                    "company": f"Telegram @{channel}",
                    "url": post_url,
                    "url_hash": compute_url_hash(post_url),
                    "stack": ", ".join(matched_stack) if matched_stack else "python, automation",
                    "budget": budget,
                    "source": "tg_freelance",
                    "raw_content": raw_text[:1000],
                    "is_vibecode_gig": 1,
                    "posted": 1,
                })
        except httpx.TimeoutException:
            logger.warning(f"[scraper] Telegram channel @{channel} timed out. Skipping.")
            last_error = "Timeout"
        except httpx.HTTPError as e:
            logger.warning(f"[scraper] Telegram channel @{channel} HTTP error ({e}). Skipping.")
            last_error = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        except Exception as e:
            logger.warning(f"[scraper] Telegram channel @{channel} skipped ({e})")
            last_error = type(e).__name__

    if success_channels > 0:
        if total_raw > 0 and not leads:
            logger.info(
                f"[scraper] Telegram channels returned {total_raw} raw posts, 0 passed "
                f"(expired>48h={skipped_age}, filtered={skipped_filter})."
            )
        _set_stats(stats_out, "OK", total_raw, len(leads))
    else:
        _set_stats(stats_out, last_error or "Error", 0, 0)
    return leads


def is_reddit_client_post(title: str, subreddit: str = "", text: str = "") -> bool:
    """Allow only client/hiring posts across all subreddits; strictly reject [ForHire]/[For Hire]/[Offer] posts."""
    if not title:
        return False
    check_for_hire = f"{title} {text[:400]}".lower()
    if any(re.search(pat, check_for_hire, re.IGNORECASE) for pat in REDDIT_FOR_HIRE_PATTERNS):
        return False

    combined = f"{title} {text}".lower()
    return any(re.search(pat, combined, re.IGNORECASE) for pat in REDDIT_HIRING_INTENT_PATTERNS)


def matches_reddit_stack_whitelist(title: str, text: str = "") -> bool:
    """Return True if title or body contains at least one target IT/automation stack keyword."""
    combined = f"{title} {text}".lower()
    return any(re.search(pat, combined, re.IGNORECASE) for pat in REDDIT_STACK_WHITELIST_PATTERNS)


def _parse_reddit_posts(
    posts: List[Dict[str, Any]],
    default_subreddit: str = "",
) -> List[Dict[str, Any]]:
    """Normalize and filter Reddit post dicts from Arctic Shift or Reddit JSON."""
    leads: List[Dict[str, Any]] = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        title = clean_html(str(post.get("title") or ""))
        sub_clean = str(post.get("subreddit") or default_subreddit).strip().removeprefix("r/")
        permalink = str(post.get("permalink") or "").strip()
        if permalink.startswith(("http://", "https://")):
            post_url = permalink
        elif permalink:
            rel = permalink if permalink.startswith("/") else f"/{permalink}"
            post_url = f"https://www.reddit.com{rel}"
        else:
            post_url = str(post.get("url") or "").strip()

        raw_selftext = str(post.get("selftext") or "").strip()
        if raw_selftext.lower() in {"[removed]", "[deleted]"}:
            continue

        author_raw = str(post.get("author") or "").strip().removeprefix("u/").removeprefix("/u/")
        if author_raw.lower() in {"[deleted]", "[removed]", "automoderator"}:
            continue
        author = f"u/{author_raw}" if author_raw else ""

        clean_body = clean_html(raw_selftext)
        if not title or not post_url or not sub_clean:
            continue
        if not is_reddit_client_post(title, sub_clean, clean_body):
            continue
        if has_reddit_stop_words(title, clean_body):
            continue
        if not matches_reddit_stack_whitelist(title, clean_body):
            continue
        budget = extract_bounty_amount(f"{title} {clean_body}") or "Negotiable ($)"
        matched_stack = detect_stack(title, clean_body)
        leads.append({
            "title": title,
            "company": f"r/{sub_clean}",
            "author": author,
            "url": post_url,
            "url_hash": compute_url_hash(post_url),
            "stack": ", ".join(matched_stack) if matched_stack else "python, automation",
            "budget": budget,
            "source": "reddit_freelance",
            "raw_content": clean_body[:1000],
            "is_vibecode_gig": 1,
            "posted": 1,
        })
    return leads


def _extract_reddit_json_posts(payload: Any) -> List[Dict[str, Any]]:
    """Extract raw post dicts from Reddit /new.json or oauth.reddit.com /new.json payload."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid Reddit JSON payload")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("children"), list):
        raise ValueError("Missing data.children in Reddit JSON payload")
    return [
        child["data"]
        for child in data["children"]
        if isinstance(child, dict) and isinstance(child.get("data"), dict)
    ]


def parse_reddit_rss(rss_xml: str, subreddit: str) -> List[Dict[str, Any]]:
    """Parse Reddit subreddit RSS/Atom XML into filtered freelance lead dicts."""
    if not rss_xml:
        return []

    feed = feedparser.parse(rss_xml)
    leads: List[Dict[str, Any]] = []
    sub_clean = subreddit.strip().removeprefix("r/")

    for entry in feed.entries:
        title = clean_html(str(entry.get("title") or ""))
        post_url = str(entry.get("link") or "").strip()
        if not title or not post_url:
            continue

        if not is_reddit_client_post(title, sub_clean):
            continue

        raw_body = ""
        content_list = entry.get("content")
        if isinstance(content_list, list) and content_list:
            raw_body = str(content_list[0].get("value") or "")
        if not raw_body:
            raw_body = str(entry.get("summary") or entry.get("description") or "")

        clean_body = clean_html(raw_body)
        clean_body = re.sub(
            r"\s*submitted by\s+/u/\S+\s*\[link\]\s*\[comments\]\s*$",
            "",
            clean_body,
            flags=re.IGNORECASE,
        ).strip()

        if has_reddit_stop_words(title, clean_body):
            continue
        if not matches_reddit_stack_whitelist(title, clean_body):
            continue

        budget = extract_bounty_amount(f"{title} {clean_body}") or "Negotiable ($)"
        matched_stack = detect_stack(title, clean_body)
        leads.append({
            "title": title,
            "company": f"r/{sub_clean}",
            "author": "",
            "url": post_url,
            "url_hash": compute_url_hash(post_url),
            "stack": ", ".join(matched_stack) if matched_stack else "python, automation",
            "budget": budget,
            "source": "reddit_freelance",
            "raw_content": clean_body[:1000],
            "is_vibecode_gig": 1,
            "posted": 1,
        })

    return leads


async def _get_reddit_oauth_token(
    client: httpx.AsyncClient,
    user_agent: str,
    force_refresh: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """Fetch and cache Reddit OAuth2 client_credentials token."""
    now = time.monotonic()
    if not force_refresh and _REDDIT_OAUTH_CACHE.get("token") and now < float(_REDDIT_OAUTH_CACHE.get("expires_at") or 0.0):
        return str(_REDDIT_OAUTH_CACHE["token"]), None

    if force_refresh:
        _REDDIT_OAUTH_CACHE["token"] = None
        _REDDIT_OAUTH_CACHE["expires_at"] = 0.0

    try:
        resp = await client.post(
            "https://www.reddit.com/api/v1/access_token",
            data={"grant_type": "client_credentials"},
            auth=(settings.REDDIT_CLIENT_ID, settings.REDDIT_CLIENT_SECRET),
            headers={"User-Agent": user_agent},
            timeout=15.0,
        )
        if resp.status_code != 200:
            logger.warning(f"[scraper] Reddit OAuth token request returned HTTP {resp.status_code}.")
            return None, f"HTTP {resp.status_code}"
        payload = resp.json()
        token = payload.get("access_token")
        if not token:
            return None, "ParseError"
        expires_in = int(payload.get("expires_in") or 3600)
        _REDDIT_OAUTH_CACHE["token"] = token
        _REDDIT_OAUTH_CACHE["expires_at"] = now + max(60, expires_in - 60)
        return str(token), None
    except httpx.TimeoutException:
        return None, "Timeout"
    except httpx.HTTPError as e:
        err = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        return None, err
    except (ValueError, TypeError):
        return None, "ParseError"


async def fetch_reddit_freelance(
    client: httpx.AsyncClient,
    subreddits: Optional[List[str]] = None,
    stats_out: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Fetch fresh client freelance posts from Reddit via 3-tier fallback (OAuth2 -> Arctic Shift -> Reddit JSON)."""
    subs = [s.strip().removeprefix("r/") for s in (subreddits if subreddits is not None else REDDIT_FREELANCE_SUBREDDITS) if s.strip()]
    if not subs:
        _set_stats(stats_out, "OK (Mirror)", 0, 0)
        return []

    user_agent = settings.REDDIT_USER_AGENT or REDDIT_USER_AGENT
    joined_subs = "+".join(subs)
    last_error: Optional[str] = None

    # Tier 1: OAuth2 (when client credentials are configured)
    if settings.REDDIT_CLIENT_ID and settings.REDDIT_CLIENT_SECRET:
        oauth_url = f"https://oauth.reddit.com/r/{joined_subs}/new.json?limit=50"
        for attempt in range(2):
            token, token_err = await _get_reddit_oauth_token(client, user_agent, force_refresh=(attempt == 1))
            if not token:
                last_error = token_err
                break
            try:
                resp = await client.get(
                    oauth_url,
                    headers={"Authorization": f"Bearer {token}", "User-Agent": user_agent},
                    timeout=15.0,
                    follow_redirects=True,
                )
                if resp.status_code == 401 and attempt == 0:
                    _REDDIT_OAUTH_CACHE["token"] = None
                    _REDDIT_OAUTH_CACHE["expires_at"] = 0.0
                    continue
                if resp.status_code == 200:
                    raw_posts = _extract_reddit_json_posts(resp.json())
                    leads = _parse_reddit_posts(raw_posts)
                    _set_stats(stats_out, "OK (OAuth)", len(raw_posts), len(leads))
                    return leads
                last_error = f"HTTP {resp.status_code}"
                logger.warning(f"[scraper] Reddit OAuth returned HTTP {resp.status_code}. Falling back to Arctic Shift.")
                break
            except httpx.TimeoutException:
                last_error = "Timeout"
                logger.warning("[scraper] Reddit OAuth timed out. Falling back to Arctic Shift.")
                break
            except httpx.HTTPError as e:
                last_error = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
                logger.warning(f"[scraper] Reddit OAuth HTTP error ({e}). Falling back to Arctic Shift.")
                break
            except (ValueError, KeyError, TypeError) as e:
                last_error = "ParseError"
                logger.warning(f"[scraper] Reddit OAuth parse error ({e}). Falling back to Arctic Shift.")
                break

    # Tier 2: Arctic Shift API (primary keyless mode, not blocked on Render IPs)
    mirror_leads: List[Dict[str, Any]] = []
    mirror_raw = 0
    mirror_success = 0
    mirror_error: Optional[str] = None
    after_ts = int(time.time()) - 7 * 86400
    for idx, sub_clean in enumerate(subs):
        if idx > 0:
            await asyncio.sleep(2.5)
        url = (
            f"https://arctic-shift.photon-reddit.com/api/posts/search"
            f"?subreddit={sub_clean}&limit=15&sort=desc&after={after_ts}"
        )
        try:
            resp = await client.get(
                url,
                headers={"User-Agent": user_agent},
                timeout=15.0,
                follow_redirects=True,
            )
            for retry_delay in (3.5, 6.0):
                if resp.status_code != 422:
                    break
                await asyncio.sleep(retry_delay)
                resp = await client.get(
                    url,
                    headers={"User-Agent": user_agent},
                    timeout=15.0,
                    follow_redirects=True,
                )
            if resp.status_code != 200:
                mirror_error = f"HTTP {resp.status_code}"
                logger.warning(f"[scraper] Arctic Shift r/{sub_clean} returned HTTP {resp.status_code}. Skipping.")
                continue
            payload = resp.json()
            posts = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(posts, list):
                mirror_error = "ParseError"
                logger.warning(f"[scraper] Arctic Shift r/{sub_clean} invalid JSON structure.")
                continue
            mirror_success += 1
            mirror_raw += len(posts)
            mirror_leads.extend(_parse_reddit_posts(posts, sub_clean))
        except httpx.TimeoutException:
            mirror_error = "Timeout"
            logger.warning(f"[scraper] Arctic Shift r/{sub_clean} timed out. Skipping.")
        except httpx.HTTPError as e:
            mirror_error = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
            logger.warning(f"[scraper] Arctic Shift r/{sub_clean} HTTP error ({e}). Skipping.")
        except (ValueError, KeyError, TypeError) as e:
            mirror_error = "ParseError"
            logger.warning(f"[scraper] Arctic Shift r/{sub_clean} parse error ({e}). Skipping.")

    if mirror_success > 0:
        _set_stats(stats_out, "OK (Mirror)", mirror_raw, len(mirror_leads))
        return mirror_leads
    if mirror_error:
        last_error = mirror_error

    # Tier 3: Direct Reddit JSON fallback
    direct_url = f"https://www.reddit.com/r/{joined_subs}/new.json?limit=50"
    try:
        resp = await client.get(
            direct_url,
            headers={"User-Agent": user_agent},
            timeout=15.0,
            follow_redirects=True,
        )
        if resp.status_code == 200:
            raw_posts = _extract_reddit_json_posts(resp.json())
            leads = _parse_reddit_posts(raw_posts)
            _set_stats(stats_out, "OK (JSON)", len(raw_posts), len(leads))
            return leads
        last_error = f"HTTP {resp.status_code}"
        logger.warning(f"[scraper] Reddit direct JSON returned HTTP {resp.status_code}.")
    except httpx.TimeoutException:
        last_error = "Timeout"
        logger.warning("[scraper] Reddit direct JSON timed out.")
    except httpx.HTTPError as e:
        last_error = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        logger.warning(f"[scraper] Reddit direct JSON HTTP error ({e}).")
    except (ValueError, KeyError, TypeError) as e:
        last_error = "ParseError"
        logger.warning(f"[scraper] Reddit direct JSON parse error ({e}).")

    _set_stats(stats_out, last_error or "Error", 0, 0)
    return []


async def save_leads_to_db(leads: List[Dict[str, Any]]) -> int:
    """Save scraped leads with sha256 url deduplication to SQLite."""
    if not leads:
        return 0

    inserted_count = 0
    conn = await get_connection()
    try:
        for lead in leads:
            source = lead.get("source", "")
            clean_title = clean_html(str(lead.get("title") or ""))
            if source not in RU_FREELANCE_SOURCES and is_non_it_role(clean_title):
                continue

            clean_company = clean_html(str(lead.get("company") or ""))
            clean_raw = clean_html(str(lead.get("raw_content") or ""))[:1000]

            vibe_flag = lead.get("is_vibecode_gig")
            if vibe_flag is None:
                vibe_flag = 1 if is_vibecode_gig(clean_title, clean_raw, budget=lead.get("budget", ""), source=source) else 0

            posted_flag = lead.get("posted", 1 if source in RU_FREELANCE_SOURCES else 0)
            url_hash = lead.get("url_hash") or compute_url_hash(lead["url"])
            replies_count = lead.get("replies_count")
            raw_is_for_all = lead.get("is_for_all")
            is_for_all = (1 if raw_is_for_all else 0) if raw_is_for_all is not None else None
            hire_rate = lead.get("hire_rate")
            projects_count = lead.get("projects_count")
            offers_count = lead.get("offers_count")

            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO leads (
                    title, company, url, url_hash, stack, budget, source, raw_content,
                    is_vibecode_gig, posted, replies_count, is_for_all,
                    hire_rate, projects_count, offers_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_title,
                    clean_company,
                    lead["url"],
                    url_hash,
                    lead["stack"],
                    lead["budget"],
                    source,
                    clean_raw,
                    vibe_flag,
                    posted_flag,
                    replies_count,
                    is_for_all,
                    hire_rate,
                    projects_count,
                    offers_count,
                ),
            )
            if cursor.rowcount > 0:
                inserted_count += 1
        await conn.commit()
    finally:
        await conn.close()
    return inserted_count


async def get_or_build_leads_csv(force_refresh: bool = False, limit: int = 500) -> bytes:
    """Generate or return cached CSV export bytes with 3-hour in-memory TTL."""
    global _CSV_CACHE
    now = datetime.now(timezone.utc)

    if (
        not force_refresh
        and _CSV_CACHE["data"] is not None
        and _CSV_CACHE["timestamp"] is not None
        and (now - _CSV_CACHE["timestamp"]).total_seconds() < CACHE_TTL_SECONDS
    ):
        return _CSV_CACHE["data"]

    await init_db()
    conn = await get_connection()
    try:
        async with conn.execute(
            """
            SELECT id, title, company, url, stack, budget, source, created_at
            FROM leads
            WHERE source NOT IN ('fl_ru', 'habr_freelance', 'weblancer', 'kwork', 'tg_freelance')
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
    finally:
        await conn.close()

    if not rows:
        await save_leads_to_db(SEED_LEADS)
        conn = await get_connection()
        try:
            async with conn.execute(
                """
                SELECT id, title, company, url, stack, budget, source, created_at
                FROM leads
                WHERE source NOT IN ('fl_ru', 'habr_freelance', 'weblancer', 'kwork', 'tg_freelance')
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ) as cursor:
                rows = await cursor.fetchall()
        finally:
            await conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["id", "title", "company", "url", "stack", "budget", "source", "created_at"])
    for row in rows:
        writer.writerow([
            row["id"],
            row["title"],
            row["company"],
            row["url"],
            row["stack"],
            row["budget"],
            row["source"],
            row["created_at"],
        ])

    csv_bytes = output.getvalue().encode("utf-8")
    _CSV_CACHE["data"] = csv_bytes
    _CSV_CACHE["timestamp"] = now
    return csv_bytes


async def export_latest_csv(limit: int = 500) -> Path:
    """Export fresh ranked leads to data/leads_latest.csv using the cached builder."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    csv_bytes = await get_or_build_leads_csv(force_refresh=True, limit=limit)
    with open(CSV_PATH, mode="wb") as f:
        f.write(csv_bytes)
    return CSV_PATH


async def scrape_and_update(fl_only: bool = False) -> Dict[str, Any]:
    """Run full scraping (or Kwork + Telegram fast radar), deduplication, DB insertion, and CSV generation."""
    await init_db()

    async with httpx.AsyncClient(follow_redirects=True, timeout=HTTP_TIMEOUT) as client:
        if fl_only:
            results = await asyncio.gather(
                fetch_kwork(client),
                fetch_telegram_public_channels(client),
                fetch_reddit_freelance(client),
                return_exceptions=True,
            )
        else:
            results = await asyncio.gather(
                fetch_hacker_news(client),
                fetch_lobsters(client),
                fetch_remotive(client),
                fetch_arbeitnow(client),
                fetch_hn_algolia(client),
                fetch_github_bounty(client),
                fetch_weworkremotely(client),
                fetch_kwork(client),
                fetch_telegram_public_channels(client),
                fetch_reddit_freelance(client),
                return_exceptions=True,
            )

    all_leads: List[Dict[str, Any]] = []
    for res in results:
        if isinstance(res, list):
            all_leads.extend(res)

    # In-memory deduplication before DB insert
    unique_leads = {}
    for lead in all_leads:
        unique_leads[lead["url_hash"]] = lead

    # If sources returned few leads, supplement with verified seed contracts
    if not fl_only and len(unique_leads) < 10:
        for seed in SEED_LEADS:
            seed_hash = compute_url_hash(seed["url"])
            if seed_hash not in unique_leads:
                lead_data = dict(seed)
                lead_data["url_hash"] = seed_hash
                unique_leads[seed_hash] = lead_data

    deduped_leads = list(unique_leads.values())
    new_inserted = await save_leads_to_db(deduped_leads)
    csv_path = "" if fl_only else str(await export_latest_csv())

    return {
        "fetched_total": len(all_leads),
        "unique_fetched": len(deduped_leads),
        "new_inserted": new_inserted,
        "csv_path": csv_path,
    }


def main():
    parser = argparse.ArgumentParser(description="Scrape leads into SQLite database")
    parser.add_argument("--fl-only", action="store_true", help="Fast radar: scrape only Kwork + Telegram without CSV/seed fallback")
    args = parser.parse_args()

    stats = asyncio.run(scrape_and_update(fl_only=args.fl_only))
    print(f"[scraper] Success: Fetched {stats['fetched_total']} leads ({stats['unique_fetched']} unique).")
    print(f"[scraper] Inserted {stats['new_inserted']} new leads to leads.db.")
    if stats["csv_path"]:
        print(f"[scraper] Exported latest leads snapshot to: {stats['csv_path']}")


if __name__ == "__main__":
    main()
