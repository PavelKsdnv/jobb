#!/usr/bin/env python3
"""Scrape all job listings from dev.bg into a local SQLite database.

dev.bg is a WordPress + WP Job Manager site behind Cloudflare. Listings are
server-rendered HTML, so we only need `requests` + BeautifulSoup. We crawl every
category page by page, parse the job cards, dedupe by job_id across categories,
and upsert into SQLite with first_seen/last_seen timestamps so re-runs track the
board over time. Filtering is left to the user via SQL.
"""

import argparse
import datetime as dt
import re
import sqlite3
import sys
import time

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# The 46 category/tech slugs found in the dev.bg sitemap.
CATEGORIES = [
    "android-development",
    "angular",
    "automation-qa",
    "back-end-development",
    "bi-data-visualization",
    "big-data",
    "business-analyst",
    "c",
    "customer-support",
    "data-science",
    "database-engineer",
    "devops",
    "erp-crm-development",
    "etl-data-warehouse",
    "front-end-development",
    "full-stack-development",
    "go",
    "hardware-and-engineering",
    "ios-development",
    "it-management",
    "it-project-management",
    "it-security",
    "java",
    "javascript",
    "junior-intern",
    "manual-qa",
    "ml-ai-data",
    "mobile-development",
    "net",
    "node-js",
    "operations",
    "php",
    "pm-ba-and-more",
    "product-management",
    "product-owner",
    "python",
    "quality-assurance",
    "react",
    "ruby",
    "salesforce",
    "sap",
    "sysadmin",
    "technical-support",
    "technical-writer",
    "ui-ux-and-arts",
    "vue-js",
]

BASE_URL = "https://dev.bg/company/jobs/{slug}/page/{page}/"

# Directory page listing every company profile (one page, ~all companies).
COMPANIES_URL = "https://dev.bg/company/"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_DELAY = 1.5
REQUEST_TIMEOUT = 30

# Bulgarian month names (and common abbreviations) -> month number.
BG_MONTHS = {
    "яну": 1,
    "фев": 2,
    "мар": 3,
    "апр": 4,
    "май": 5,
    "юни": 6,
    "юли": 7,
    "авг": 8,
    "сеп": 9,
    "окт": 10,
    "ное": 11,
    "дек": 12,
}

# Badge texts that indicate a work model rather than a location.
WORK_MODEL_PATTERNS = {
    "remote": "Remote",
    "дистанционно": "Remote",
    "fully remote": "Remote",
    "изцяло дистанционно": "Remote",
    "hybrid": "Hybrid",
    "хибрид": "Hybrid",
    "хибридна": "Hybrid",
    "on-site": "On-site",
    "office": "On-site",
    "в офиса": "On-site",
}


def build_session() -> requests.Session:
    """Create a requests session with a browser UA and retry/backoff."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9,bg;q=0.8",
        }
    )
    retry = Retry(
        total=4,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def parse_bg_date(text: str, today: dt.date) -> str | None:
    """Parse a Bulgarian post date like '25 юни' / 'днес' / 'вчера' to ISO date."""
    if not text:
        return None
    raw = text.strip().lower()
    if not raw:
        return None
    if "днес" in raw:
        return today.isoformat()
    if "вчера" in raw:
        return (today - dt.timedelta(days=1)).isoformat()

    match = re.search(r"(\d{1,2})\s+([а-я]+)", raw)
    if not match:
        return None
    day = int(match.group(1))
    month_word = match.group(2)
    month = None
    for prefix, num in BG_MONTHS.items():
        if month_word.startswith(prefix):
            month = num
            break
    if month is None:
        return None

    # Posts have no year; infer it. If the parsed month/day is in the future
    # relative to today, it belongs to the previous year.
    year = today.year
    try:
        candidate = dt.date(year, month, day)
    except ValueError:
        return None
    if candidate > today:
        try:
            candidate = dt.date(year - 1, month, day)
        except ValueError:
            return None
    return candidate.isoformat()


def classify_badges(badges: list[str]) -> tuple[list[str], str | None]:
    """Split badge texts into locations and a single work model."""
    locations: list[str] = []
    work_model: str | None = None
    for badge in badges:
        text = badge.strip()
        if not text:
            continue
        lowered = text.lower()
        matched = None
        for pattern, label in WORK_MODEL_PATTERNS.items():
            if pattern in lowered:
                matched = label
                break
        if matched:
            # Prefer Remote > Hybrid > On-site if multiple show up.
            if work_model is None or (matched == "Remote" and work_model != "Remote"):
                work_model = matched
        else:
            locations.append(text)
    return locations, work_model


def parse_card(card, today: dt.date) -> dict | None:
    """Parse a single .job-list-item card into a dict of fields."""
    job_id = card.get("data-job-id")
    if not job_id:
        return None
    job_id = job_id.strip()

    title_el = card.select_one("h6.job-title")
    title = title_el.get_text(strip=True) if title_el else None

    company_el = card.select_one("span.company-name")
    company = company_el.get_text(strip=True) if company_el else None

    link_el = card.select_one("a.overlay-link")
    url = link_el.get("href") if link_el else None

    logo_el = card.select_one("img.company-logo")
    logo_url = None
    if logo_el:
        logo_url = logo_el.get("data-src") or logo_el.get("src")

    date_el = card.select_one("span.date")
    posted_text = date_el.get_text(strip=True) if date_el else None
    posted_date = parse_bg_date(posted_text, today) if posted_text else None

    badges = [b.get_text(strip=True) for b in card.select(".tags-wrap .badge")]
    locations, work_model = classify_badges(badges)

    skills = []
    for img in card.select(".tech-stack-item img[title]"):
        title_attr = img.get("title")
        if title_attr:
            title_attr = title_attr.strip()
            if title_attr and title_attr not in skills:
                skills.append(title_attr)

    is_premium = 1 if "is-premium" in (card.get("class") or []) else 0

    return {
        "job_id": job_id,
        "title": title,
        "company": company,
        "url": url,
        "logo_url": logo_url,
        "posted_text": posted_text,
        "posted_date": posted_date,
        "locations": ", ".join(locations),
        "work_model": work_model,
        "skills": ", ".join(skills),
        "is_premium": is_premium,
    }


def parse_int(text: str | None) -> int | None:
    """Extract the first integer from a value string (handles '1 830', '~100')."""
    if not text:
        return None
    match = re.search(r"\d[\d\s.,]*", text)
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(0))
    return int(digits) if digits else None


def parse_company_card(item) -> dict | None:
    """Parse one .company-list-item from the company directory page."""
    company_id = item.get("data-company-id")
    if not company_id:
        return None
    company_id = company_id.strip()

    link_el = item.select_one("a.overlay-link")
    url = link_el.get("href").strip() if link_el and link_el.get("href") else None

    name_el = item.select_one(".company-name")
    name = name_el.get_text(strip=True) if name_el else None

    slug = (item.get("data-company-name") or "").strip() or None

    logo_el = item.select_one("img.company-logo")
    logo_url = None
    if logo_el:
        logo_url = logo_el.get("data-src") or logo_el.get("src")

    return {
        "company_id": company_id,
        "name": name,
        "slug": slug,
        "url": url,
        "logo_url": logo_url,
    }


def parse_company_info(soup) -> dict:
    """Parse the key/value fact boxes on a company profile page.

    Each fact is a `div.box-company-info` with a label <p> and a value <p>.
    Labels are stable Bulgarian strings, so we match on substrings.
    """
    info = {
        "employees_global": None,
        "employees_bg": None,
        "employees_it_bg": None,
        "founded_year": None,
        "office_bg_since": None,
        "offices_bg": None,
    }
    for box in soup.select("div.box-company-info"):
        ps = box.find_all("p")
        if len(ps) < 2:
            continue
        label = ps[0].get_text(strip=True).lower()
        value = ps[1].get_text(strip=True)
        if "глобален мащаб" in label:
            info["employees_global"] = parse_int(value)
        elif "it отдел" in label:
            info["employees_it_bg"] = parse_int(value)
        elif "служители в българия" in label:
            info["employees_bg"] = parse_int(value)
        elif "основаване" in label:
            info["founded_year"] = parse_int(value)
        elif "от кога" in label:
            info["office_bg_since"] = parse_int(value)
        elif "офиси" in label:
            info["offices_bg"] = value or None
    return info


def init_db(path: str) -> sqlite3.Connection:
    """Open the SQLite database and ensure the jobs/companies tables exist."""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id      TEXT PRIMARY KEY,
            title       TEXT,
            company     TEXT,
            company_id  TEXT,
            url         TEXT,
            logo_url    TEXT,
            posted_text TEXT,
            posted_date TEXT,
            locations   TEXT,
            work_model  TEXT,
            skills      TEXT,
            is_premium  INTEGER,
            categories  TEXT,
            first_seen  TEXT,
            last_seen   TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS companies (
            company_id       TEXT PRIMARY KEY,
            name             TEXT,
            slug             TEXT,
            url              TEXT,
            logo_url         TEXT,
            employees_global INTEGER,
            employees_bg     INTEGER,
            employees_it_bg  INTEGER,
            founded_year     INTEGER,
            office_bg_since  INTEGER,
            offices_bg       TEXT,
            first_seen       TEXT,
            last_seen        TEXT
        )
        """
    )
    # Migrate older DBs that predate the company_id column on jobs.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
    if "company_id" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN company_id TEXT")
    conn.commit()
    return conn


def upsert_job(conn: sqlite3.Connection, job: dict, slug: str, now: str) -> bool:
    """Insert or update a job. Returns True if it was a brand-new row."""
    cur = conn.execute("SELECT categories FROM jobs WHERE job_id = ?", (job["job_id"],))
    row = cur.fetchone()

    if row is None:
        categories = slug
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, title, company, url, logo_url, posted_text, posted_date,
                locations, work_model, skills, is_premium, categories,
                first_seen, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job["job_id"],
                job["title"],
                job["company"],
                job["url"],
                job["logo_url"],
                job["posted_text"],
                job["posted_date"],
                job["locations"],
                job["work_model"],
                job["skills"],
                job["is_premium"],
                categories,
                now,
                now,
            ),
        )
        return True

    existing = row[0] or ""
    cats = [c for c in existing.split(",") if c]
    if slug not in cats:
        cats.append(slug)
    categories = ",".join(cats)
    conn.execute(
        """
        UPDATE jobs SET
            title = ?, company = ?, url = ?, logo_url = ?, posted_text = ?,
            posted_date = ?, locations = ?, work_model = ?, skills = ?,
            is_premium = ?, categories = ?, last_seen = ?
        WHERE job_id = ?
        """,
        (
            job["title"],
            job["company"],
            job["url"],
            job["logo_url"],
            job["posted_text"],
            job["posted_date"],
            job["locations"],
            job["work_model"],
            job["skills"],
            job["is_premium"],
            categories,
            now,
            job["job_id"],
        ),
    )
    return False


def crawl_category(
    session: requests.Session,
    conn: sqlite3.Connection,
    slug: str,
    delay: float,
    max_pages: int | None,
    today: dt.date,
    now: str,
    seen_ids: set,
) -> tuple[int, int]:
    """Crawl one category page by page. Returns (new_count, total_cards)."""
    new_count = 0
    total_cards = 0
    page = 1
    while True:
        if max_pages is not None and page > max_pages:
            break
        url = BASE_URL.format(slug=slug, page=page)
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        except requests.RequestException as exc:
            print(f"  [{slug}] page {page}: request error: {exc}", file=sys.stderr)
            break

        if resp.status_code == 404:
            print(f"  [{slug}] page {page}: 404 (end of category)")
            break
        if resp.status_code != 200:
            print(
                f"  [{slug}] page {page}: HTTP {resp.status_code}, stopping",
                file=sys.stderr,
            )
            break

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.select("div.job-list-item[data-job-id]")
        if not cards:
            print(f"  [{slug}] page {page}: 0 cards (end of category)")
            break

        page_new = 0
        for card in cards:
            job = parse_card(card, today)
            if not job:
                continue
            total_cards += 1
            seen_ids.add(job["job_id"])
            if upsert_job(conn, job, slug, now):
                new_count += 1
                page_new += 1
        conn.commit()
        print(
            f"  [{slug}] page {page}: {len(cards)} cards ({page_new} new)"
        )

        page += 1
        time.sleep(delay)

    return new_count, total_cards


def upsert_company(conn: sqlite3.Connection, company: dict, now: str) -> bool:
    """Insert or update a company row. Returns True if it was a new row."""
    cur = conn.execute(
        "SELECT 1 FROM companies WHERE company_id = ?", (company["company_id"],)
    )
    is_new = cur.fetchone() is None
    conn.execute(
        """
        INSERT INTO companies (
            company_id, name, slug, url, logo_url, employees_global,
            employees_bg, employees_it_bg, founded_year, office_bg_since,
            offices_bg, first_seen, last_seen
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(company_id) DO UPDATE SET
            name = excluded.name,
            slug = excluded.slug,
            url = excluded.url,
            logo_url = excluded.logo_url,
            employees_global = excluded.employees_global,
            employees_bg = excluded.employees_bg,
            employees_it_bg = excluded.employees_it_bg,
            founded_year = excluded.founded_year,
            office_bg_since = excluded.office_bg_since,
            offices_bg = excluded.offices_bg,
            last_seen = excluded.last_seen
        """,
        (
            company["company_id"],
            company["name"],
            company["slug"],
            company["url"],
            company["logo_url"],
            company["employees_global"],
            company["employees_bg"],
            company["employees_it_bg"],
            company["founded_year"],
            company["office_bg_since"],
            company["offices_bg"],
            now,
            now,
        ),
    )
    return is_new


def crawl_companies(
    session: requests.Session,
    conn: sqlite3.Connection,
    delay: float,
    now: str,
    only_with_jobs: bool,
) -> tuple[int, int]:
    """Scrape the company directory + each profile page for employee counts.

    Returns (new_count, scraped_count).
    """
    try:
        resp = session.get(COMPANIES_URL, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        print(f"  companies: request error: {exc}", file=sys.stderr)
        return 0, 0
    if resp.status_code != 200:
        print(f"  companies: HTTP {resp.status_code}, skipping", file=sys.stderr)
        return 0, 0

    soup = BeautifulSoup(resp.text, "html.parser")
    cards = [
        c
        for c in (parse_company_card(it) for it in soup.select("div.company-list-item"))
        if c and c["url"]
    ]
    print(f"  found {len(cards)} companies in directory")

    if only_with_jobs:
        rows = conn.execute(
            "SELECT DISTINCT company FROM jobs WHERE company IS NOT NULL"
        ).fetchall()
        wanted = {r[0].strip().lower() for r in rows if r[0]}
        cards = [c for c in cards if c["name"] and c["name"].strip().lower() in wanted]
        print(f"  {len(cards)} of them have jobs in the DB (use --all-companies for all)")

    new_count = 0
    for i, card in enumerate(cards, 1):
        try:
            r = session.get(card["url"], timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            print(f"  [{card['name']}] request error: {exc}", file=sys.stderr)
            continue
        if r.status_code != 200:
            print(f"  [{card['name']}] HTTP {r.status_code}", file=sys.stderr)
            time.sleep(delay)
            continue

        info = parse_company_info(BeautifulSoup(r.text, "html.parser"))
        record = {**card, **info}
        if upsert_company(conn, record, now):
            new_count += 1
        conn.commit()

        # Link this company to its jobs by display name (case-insensitive).
        if card["name"]:
            conn.execute(
                "UPDATE jobs SET company_id = ? WHERE LOWER(TRIM(company)) = ?",
                (card["company_id"], card["name"].strip().lower()),
            )
            conn.commit()

        print(
            f"  [{i}/{len(cards)}] {card['name']}: "
            f"employees_bg={info['employees_bg']} global={info['employees_global']}"
        )
        time.sleep(delay)

    return new_count, len(cards)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Scrape all dev.bg job listings into a SQLite database."
    )
    parser.add_argument(
        "--db", default="devbg_jobs.db", help="SQLite database path (default: devbg_jobs.db)"
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help="Seconds to sleep between requests (default: 1.5)",
    )
    parser.add_argument(
        "--categories",
        nargs="+",
        default=None,
        help="Subset of category slugs to crawl (default: all)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Max pages per category (debug cap)",
    )
    parser.add_argument(
        "--no-companies",
        action="store_true",
        help="Skip scraping company profiles (employee counts etc.)",
    )
    parser.add_argument(
        "--companies-only",
        action="store_true",
        help="Only scrape company profiles; skip job listings",
    )
    parser.add_argument(
        "--all-companies",
        action="store_true",
        help="Scrape every company in the directory, not just those with jobs in the DB",
    )
    args = parser.parse_args(argv)

    categories = args.categories if args.categories else CATEGORIES
    unknown = [c for c in categories if c not in CATEGORIES]
    if unknown:
        print(f"Warning: unknown categories not in known list: {unknown}", file=sys.stderr)

    session = build_session()
    conn = init_db(args.db)
    today = dt.date.today()
    now = dt.datetime.now().isoformat(timespec="seconds")

    seen_ids: set = set()
    total_new = 0
    if not args.companies_only:
        print(
            f"Crawling {len(categories)} categories into {args.db} "
            f"(delay={args.delay}s)..."
        )
        for i, slug in enumerate(categories, 1):
            print(f"[{i}/{len(categories)}] Category: {slug}")
            new_count, _ = crawl_category(
                session, conn, slug, args.delay, args.max_pages, today, now, seen_ids
            )
            total_new += new_count

    new_companies = scraped_companies = 0
    if args.companies_only or not args.no_companies:
        print("\nCrawling company profiles...")
        new_companies, scraped_companies = crawl_companies(
            session, conn, args.delay, now, only_with_jobs=not args.all_companies
        )

    total_unique = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    total_companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    updated = len(seen_ids) - total_new
    conn.close()

    print("\n=== Summary ===")
    if not args.companies_only:
        print(f"Jobs seen this run : {len(seen_ids)}")
        print(f"  new              : {total_new}")
        print(f"  updated          : {updated}")
        print(f"Total job rows     : {total_unique}")
    if args.companies_only or not args.no_companies:
        print(f"Companies scraped  : {scraped_companies} ({new_companies} new)")
    print(f"Total company rows : {total_companies}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
