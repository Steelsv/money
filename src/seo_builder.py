import asyncio
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Dict, List, Any
from xml.sax.saxutils import escape

from jinja2 import Environment, FileSystemLoader

from src.config import settings
from src.db import get_connection

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = PROJECT_ROOT / "docs"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

STACK_METADATA: Dict[str, Dict[str, str]] = {
    "python": {
        "title": "Remote Python Contracts & High-Paying B2B Gigs",
        "heading": "Remote Python B2B Contracts & Freelance Gigs",
        "subheading": "Curated remote contract roles in FastAPI, Django, and automated backend infrastructure.",
    },
    "ai": {
        "title": "Remote AI & Machine Learning Engineering Contracts",
        "heading": "Remote AI & ML Engineer Contracts",
        "subheading": "Direct LLM, PyTorch, GenAI agent, and deep learning gigs for senior developers.",
    },
    "backend": {
        "title": "High-Paying Remote Backend Engineering Contracts",
        "heading": "Remote Backend Architecture Contracts",
        "subheading": "Distributed systems, Go, Node.js, and scalable cloud API gigs with transparent budgets.",
    },
    "devops": {
        "title": "Remote DevOps, Cloud & SRE Infrastructure Gigs",
        "heading": "Remote DevOps & SRE Contracts",
        "subheading": "Kubernetes, Terraform, AWS, and Cloud security contracts from global startups and agencies.",
    },
    "rust": {
        "title": "Remote Rust Systems & Web3 Infrastructure Contracts",
        "heading": "Remote Rust Engineering Contracts",
        "subheading": "High-performance systems, cryptography, and blockchain gigs with premium rates.",
    },
    "typescript": {
        "title": "Remote TypeScript & Fullstack Engineering Contracts",
        "heading": "Remote TypeScript & Fullstack Contracts",
        "subheading": "Next.js, React, Node.js, and modern fullstack contract projects with direct client access.",
    },
}


def get_bot_username() -> str:
    """Extract clean bot username for deep links."""
    return settings.BOT_USERNAME.lstrip("@")


async def fetch_all_leads() -> List[Dict[str, Any]]:
    """Retrieve all English/B2B leads from SQLite database (excluding RU freelance DM-only sources)."""
    conn = await get_connection()
    try:
        async with conn.execute(
            """
            SELECT id, title, company, url, stack, budget, source, raw_content, created_at
            FROM leads
            WHERE source NOT IN ('fl_ru', 'habr_freelance', 'weblancer', 'kwork', 'tg_freelance')
            ORDER BY id DESC
            """
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
    finally:
        await conn.close()


INDEXNOW_KEY = "9f8b4c2a1e7d3f5b0a9c8e7d6b5a4f3e"
DEFAULT_BASE_URL = "https://steelsv.github.io/money"


def generate_robots_txt(sitemap_url: str = f"{DEFAULT_BASE_URL}/sitemap.xml") -> str:
    """Generate robots.txt directing web crawlers to the sitemap."""
    return f"User-agent: *\nAllow: /\n\nSitemap: {sitemap_url}\n"


def generate_sitemap(pages: List[str], base_url: str) -> str:
    """Generate valid XML sitemap with lastmod."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]

    for page in pages:
        loc = f"{base_url.rstrip('/')}/{page.lstrip('/')}"
        priority = "1.0" if page == "index.html" else "0.8"
        xml_lines.append("  <url>")
        xml_lines.append(f"    <loc>{escape(loc)}</loc>")
        xml_lines.append(f"    <lastmod>{now_iso}</lastmod>")
        xml_lines.append("    <changefreq>daily</changefreq>")
        xml_lines.append(f"    <priority>{priority}</priority>")
        xml_lines.append("  </url>")

    xml_lines.append("</urlset>")
    return "\n".join(xml_lines)


def sanitize_teaser_snippet(text: str, max_len: int = 240) -> str:
    """Sanitize snippet to strip emails and direct URLs, keeping teaser only."""
    if not text:
        return ""
    # Mask emails
    cleaned = re.sub(r'[\w\.-]+@[\w\.-]+\.\w+', '[контакт скрыт]', text)
    # Mask URLs
    cleaned = re.sub(r'https?://[^\s]+', '[ссылка скрыта]', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rsplit(' ', 1)[0] + '...'
    return cleaned


async def build_seo_pages():
    """Build programmatic SEO landing pages, robots.txt, IndexNow key, and sitemap.xml."""
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    raw_leads = await fetch_all_leads()
    bot_username = get_bot_username()
    base_url = DEFAULT_BASE_URL

    # Prepare public teasers: sanitize text and strip direct contact URL completely
    all_leads = []
    for lead in raw_leads:
        teaser = dict(lead)
        teaser["raw_content"] = sanitize_teaser_snippet(lead.get("raw_content") or "")
        teaser.pop("url", None)
        all_leads.append(teaser)

    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    template = env.get_template("stack_page.html")
    available_tags = list(STACK_METADATA.keys())

    generated_pages = []

    # 1. Build individual stack pages
    for tag_key, meta in STACK_METADATA.items():
        filtered_leads = [
            lead for lead in all_leads
            if tag_key in [s.strip().lower() for s in (lead.get("stack") or "").split(",")]
        ]

        # If no exact match, fallback to some leads to keep the SEO page populated
        leads_for_page = filtered_leads if filtered_leads else all_leads[:15]

        filename = f"{tag_key}-remote-contracts.html"
        rendered = template.render(
            page_title=meta["title"],
            page_heading=meta["heading"],
            page_subheading=meta["subheading"],
            meta_description=f"Browse {len(leads_for_page)} verified remote {tag_key} contracts, freelance gigs and B2B opportunities. Direct client contacts via Telegram Stars.",
            canonical_url=f"{base_url}/{filename}",
            leads=leads_for_page,
            bot_username=bot_username,
            current_tag=tag_key,
            available_tags=available_tags,
        )

        out_path = DOCS_DIR / filename
        out_path.write_text(rendered, encoding="utf-8")
        generated_pages.append(filename)

    # 2. Build root index.html (aggregate of all stacks)
    index_rendered = template.render(
        page_title="Radar of High-Paying Remote IT Contracts & Gigs",
        page_heading="High-Paying Remote IT Contracts & B2B Gigs",
        page_subheading="Real-time automated radar of verified developer contracts, grants and client gigs. Zero recruiters.",
        meta_description="Real-time curated aggregator of high-paying remote developer contracts, B2B gigs and grants across Python, AI, Backend, DevOps, Rust and TypeScript.",
        canonical_url=f"{base_url}/index.html",
        leads=all_leads,
        bot_username=bot_username,
        current_tag="all",
        available_tags=available_tags,
    )
    (DOCS_DIR / "index.html").write_text(index_rendered, encoding="utf-8")
    generated_pages.insert(0, "index.html")

    # 3. Build sitemap.xml
    sitemap_content = generate_sitemap(generated_pages, base_url)
    (DOCS_DIR / "sitemap.xml").write_text(sitemap_content, encoding="utf-8")

    # 4. Build robots.txt
    robots_content = generate_robots_txt(f"{base_url}/sitemap.xml")
    (DOCS_DIR / "robots.txt").write_text(robots_content, encoding="utf-8")

    # 5. Build IndexNow Key verification file
    (DOCS_DIR / f"{INDEXNOW_KEY}.txt").write_text(INDEXNOW_KEY, encoding="utf-8")

    # 6. Google Search Console verification file
    gsc_file = "googlec0e29da8386b3d6f.html"
    (DOCS_DIR / gsc_file).write_text(f"google-site-verification: {gsc_file}\n", encoding="utf-8")

    return {
        "pages_count": len(generated_pages),
        "pages": generated_pages,
        "docs_dir": str(DOCS_DIR),
        "total_leads_used": len(all_leads),
        "robots_txt": str(DOCS_DIR / "robots.txt"),
        "indexnow_key": INDEXNOW_KEY,
    }


def main():
    stats = asyncio.run(build_seo_pages())
    print(f"[seo_builder] Success: Built {stats['pages_count']} HTML pages and sitemap.xml in {stats['docs_dir']}.")
    print(f"[seo_builder] Total leads indexed: {stats['total_leads_used']}")
    for p in stats["pages"]:
        print(f"  - docs/{p}")


if __name__ == "__main__":
    main()
