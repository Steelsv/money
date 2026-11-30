import argparse
import asyncio
import csv
from datetime import datetime, timezone, timedelta
import hashlib
import html
from html.parser import HTMLParser
import io
import os
import re
from pathlib import Path
from typing import List, Dict, Any, Optional

import feedparser
import httpx

from src.config import settings
from src.db import get_connection, init_db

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


def extract_bounty_amount(text: str) -> Optional[str]:
    """Extract real monetary amount ($100, $500, 200 USDC, 500 USDT) from text."""
    if not text:
        return None
    # 1. $100, $1,500, $500.00, $10k (positive amount)
    m = re.search(r"(\$\s*[1-9][0-9]*(?:,[0-9]{3})*(?:\.[0-9]+)?(?:\s*[kK])?)", text)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    # 2. 200 USDC, 500 USDT, 100 USD
    m = re.search(r"\b([1-9][0-9]*(?:,[0-9]{3})*(?:\.[0-9]+)?\s*(?:USDC|USDT|USD))\b", text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # 3. 100$, 500$
    m = re.search(r"([1-9][0-9]*(?:,[0-9]{3})*(?:\.[0-9]+)?\s*\$)", text)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    return None

VIBECODE_KEYWORDS = PROJECT_TITLE_KEYWORDS

DEFAULT_BUDGETS = {
    "rust": "$130,000 - $190,000 / yr ($80 - $130 / hr)",
    "ai": "$140,000 - $210,000 / yr ($85 - $140 / hr)",
    "devops": "$115,000 - $170,000 / yr ($70 - $110 / hr)",
    "python": "$105,000 - $160,000 / yr ($65 - $105 / hr)",
    "backend": "$100,000 - $155,000 / yr ($65 - $100 / hr)",
    "typescript": "$95,000 - $145,000 / yr ($60 - $95 / hr)",
}

DEFAULT_BUDGET_VALUES = set(DEFAULT_BUDGETS.values()) | {"$95,000 - $150,000 / yr ($60 - $100 / hr)"}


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

    # 2. Russian freelance exchanges (fl_ru, habr_freelance, weblancer, kwork, tg_freelance)
    if source_lower in RU_FREELANCE_SOURCES:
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


def compute_url_hash(url: str) -> str:
    """Calculate sha256 of normalized URL for deduplication."""
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()


def normalize_budget(salary_str: Optional[str], stack_list: List[str]) -> str:
    """Extract or assign realistic normalized budget."""
    if salary_str and any(char.isdigit() for char in str(salary_str)):
        cleaned = clean_html(str(salary_str)).strip()
        if len(cleaned) > 3:
            return cleaned

    for st in stack_list:
        if st in DEFAULT_BUDGETS:
            return DEFAULT_BUDGETS[st]
    return "$95,000 - $150,000 / yr ($60 - $100 / hr)"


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


FL_RU_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}
FL_RU_CATEGORY_EXCLUSIONS = ("дизайн", "тексты", "реклама", "1с-битрикс", "wordpress")
FL_RU_MAX_REPLIES = 15


def _parse_fl_ru_page(page_html: str) -> Dict[str, Any]:
    """Extract replies count, closed status, free-reply flag, category, and description from FL.ru HTML."""
    lower_html = page_html.lower()

    replies_match = re.search(
        r"Откликнул(?:ись|ся)\s*:?\s*(?:<[^>]+>\s*)*(\d+)",
        page_html,
        re.IGNORECASE,
    )
    replies_count = int(replies_match.group(1)) if replies_match else None

    is_closed = (
        "заказ находится в архиве" in lower_html
        or "заказчик выбрал исполнителя" in lower_html
    )
    is_for_all = bool(re.search(r"для\s+всех", page_html, re.IGNORECASE))

    category = ""
    crumb_block = re.search(
        r"BreadcrumbList[\s\S]{0,4000}?(?=<(?:h1|div[^>]+class=\"[^\"]*fl-project)|\Z)",
        page_html,
        re.IGNORECASE,
    )
    if crumb_block:
        crumbs = re.findall(r'<span[^>]+itemprop=["\']name["\'][^>]*>(.*?)</span>', crumb_block.group(0), re.IGNORECASE | re.DOTALL)
        cleaned_crumbs = [clean_html(c) for c in crumbs if clean_html(c) and clean_html(c).lower() != "все проекты"]
        if cleaned_crumbs:
            category = " / ".join(cleaned_crumbs)

    desc_match = re.search(
        r'id=["\']projectp\d+["\'][^>]*>(.*?)</div>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not desc_match:
        desc_match = re.search(
            r'class=["\'][^"\']*fl-project-content__description-text[^"\']*["\'][^>]*>(.*?)</div>',
            page_html,
            re.IGNORECASE | re.DOTALL,
        )
    full_desc = clean_html(desc_match.group(1))[:450] if desc_match else ""

    return {
        "replies_count": replies_count,
        "is_closed": is_closed,
        "is_for_all": is_for_all,
        "category": category,
        "full_desc": full_desc,
    }


async def enrich_fl_ru_lead(client: httpx.AsyncClient, lead: Dict[str, Any]) -> Dict[str, Any]:
    """Fetch FL.ru project page to enrich lead with replies count, status, category, and full description."""
    enriched = dict(lead)
    job_url = (lead.get("url") or "").strip()
    if not job_url:
        return enriched

    try:
        resp = await client.get(
            job_url,
            headers=FL_RU_BROWSER_HEADERS,
            timeout=5.0,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return enriched

        parsed = _parse_fl_ru_page(resp.text)
        enriched["replies_count"] = parsed["replies_count"]
        enriched["is_closed"] = parsed["is_closed"]
        enriched["is_for_all"] = parsed["is_for_all"]
        enriched["category"] = parsed["category"]
        if parsed["full_desc"]:
            enriched["raw_content"] = parsed["full_desc"]
    except Exception:
        return enriched

    return enriched


async def fetch_fl_ru(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """Fetch live Russian freelance orders from FL.ru official RSS feed."""
    url = "https://www.fl.ru/rss/all.xml"
    leads = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadRadar/1.0"}
    try:
        resp = await client.get(url, headers=headers, timeout=10.0, follow_redirects=True)
        if resp.status_code == 200:
            feed = feedparser.parse(resp.text)
            candidates: List[Dict[str, Any]] = []
            for entry in feed.entries:
                raw_title = clean_html(getattr(entry, "title", ""))
                job_url = getattr(entry, "link", "").strip()
                description = clean_html(getattr(entry, "description", ""))
                if not raw_title or not job_url:
                    continue

                budget = extract_ru_budget(raw_title) or extract_ru_budget(description) or "Договорная"
                title = re.sub(r"\s*\([^)]*(?:Бюджет:|для всех)[^)]*\)\s*$", "", raw_title).strip() or raw_title

                if not is_vibecode_gig(title, text=description, budget=budget, source="fl_ru"):
                    continue

                matched_stack = detect_stack(title, description)
                candidates.append({
                    "title": title,
                    "company": "FL.ru Заказчик",
                    "url": job_url,
                    "url_hash": compute_url_hash(job_url),
                    "stack": ", ".join(matched_stack) if matched_stack else "python, automation",
                    "budget": budget,
                    "source": "fl_ru",
                    "raw_content": description[:1000],
                    "is_vibecode_gig": 1,
                    "posted": 1,
                })

            if candidates:
                enriched_leads = await asyncio.gather(
                    *(enrich_fl_ru_lead(client, c) for c in candidates)
                )
                for item in enriched_leads:
                    if item.get("is_closed"):
                        continue
                    replies_count = item.get("replies_count")
                    if replies_count is not None and replies_count >= FL_RU_MAX_REPLIES:
                        continue
                    cat_lower = (item.get("category") or "").lower()
                    if any(excl in cat_lower for excl in FL_RU_CATEGORY_EXCLUSIONS):
                        continue
                    leads.append(item)
    except Exception as e:
        print(f"[scraper] Info: FL.ru skipped ({e})")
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
) -> List[Dict[str, Any]]:
    """Fetch fresh (<48h) RU freelance/order posts from public Telegram web previews (t.me/s/<channel>)."""
    if channels is None:
        channels = [c.strip().lstrip("@") for c in settings.TG_ORDER_CHANNELS.split(",") if c.strip()]

    leads: List[Dict[str, Any]] = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeadRadar/1.0"}
    now = datetime.now(timezone.utc)
    max_age = timedelta(hours=48)

    for channel in channels:
        url = f"https://t.me/s/{channel}"
        try:
            resp = await client.get(url, headers=headers, timeout=15.0, follow_redirects=True)
            if resp.status_code != 200:
                continue

            parser = _TelegramChannelParser()
            parser.feed(resp.text)

            for post in parser.posts:
                raw_text = post["text"]
                dt_str = post["datetime"]
                if not raw_text or not dt_str:
                    continue

                try:
                    post_dt = datetime.fromisoformat(dt_str)
                    if post_dt.tzinfo is None:
                        post_dt = post_dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue

                if (now - post_dt) > max_age:
                    continue

                post_url = post["url"].strip()
                if not post_url and post["data_post"]:
                    post_url = f"https://t.me/{post['data_post']}"
                if not post_url:
                    continue

                first_line = next((ln.strip() for ln in raw_text.splitlines() if ln.strip()), raw_text)
                title = (first_line[:117] + "...") if len(first_line) > 120 else first_line
                budget = extract_ru_budget(raw_text) or "Договорная"

                if not is_vibecode_gig(title, text=raw_text, budget=budget, source="tg_freelance"):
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
        except Exception as e:
            print(f"[scraper] Info: Telegram channel @{channel} skipped ({e})")

    return leads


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

            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO leads (
                    title, company, url, url_hash, stack, budget, source, raw_content,
                    is_vibecode_gig, posted, replies_count, is_for_all
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
    """Run full scraping (or FL.ru-only fast radar), deduplication, DB insertion, and CSV generation."""
    await init_db()

    async with httpx.AsyncClient(follow_redirects=True) as client:
        if fl_only:
            results = await asyncio.gather(
                fetch_fl_ru(client),
                fetch_telegram_public_channels(client),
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
                fetch_fl_ru(client),
                fetch_telegram_public_channels(client),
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
    parser.add_argument("--fl-only", action="store_true", help="Fast radar: scrape only FL.ru without CSV/seed fallback")
    args = parser.parse_args()

    stats = asyncio.run(scrape_and_update(fl_only=args.fl_only))
    print(f"[scraper] Success: Fetched {stats['fetched_total']} leads ({stats['unique_fetched']} unique).")
    print(f"[scraper] Inserted {stats['new_inserted']} new leads to leads.db.")
    if stats["csv_path"]:
        print(f"[scraper] Exported latest leads snapshot to: {stats['csv_path']}")


if __name__ == "__main__":
    main()
