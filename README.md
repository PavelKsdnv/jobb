# dev.bg Job Scraper → SQLite

Scrapes **all** job listings from [dev.bg](https://dev.bg) into a local SQLite
database so you can apply your own filters later with plain SQL. It crawls every
category page by page, parses the server-rendered job cards, dedupes jobs by
`job_id` across categories, and tracks the board over time with
`first_seen`/`last_seen` timestamps.

## Install

```bash
python -m pip install -r requirements.txt
```

## Run

```bash
# Full crawl of all 46 categories into devbg_jobs.db
python scraper.py

# Smoke test: just Java, first 2 pages
python scraper.py --categories java --max-pages 2

# Crawl a subset
python scraper.py --categories java python devops

# Tune politeness delay (seconds between requests)
python scraper.py --delay 2.0

# Custom database file
python scraper.py --db myjobs.db

# Only refresh company profiles (employee counts etc.), skip job listings
python scraper.py --companies-only

# Scrape jobs but skip company profiles
python scraper.py --no-companies

# Scrape every company in the directory, not just ones with jobs in the DB
python scraper.py --companies-only --all-companies
```

After scraping job listings, the crawler also visits each company's profile page
on dev.bg to collect company facts — most importantly **employee counts** — into
a `companies` table, and links every job to its company via `jobs.company_id`. By
default it only fetches profiles for companies that actually appear in your
scraped jobs.

### CLI options

| Flag               | Default          | Description                                            |
| ------------------ | ---------------- | ----------------------------------------------------- |
| `--db`             | `devbg_jobs.db`  | SQLite database path                                  |
| `--delay`          | `1.5`            | Seconds to sleep between requests                     |
| `--categories`     | all 46           | Subset of category slugs to crawl                     |
| `--max-pages`      | (none)           | Max pages per category (debug cap)                    |
| `--no-companies`   | off              | Skip scraping company profiles                        |
| `--companies-only` | off              | Only scrape company profiles; skip job listings       |
| `--all-companies`  | off              | Scrape every company, not just those with jobs in DB  |

## Schema

Table `jobs`:

| Column        | Notes                                                        |
| ------------- | ----------------------------------------------------------- |
| `job_id`      | Primary key (dev.bg job id)                                 |
| `title`       | Job title                                                    |
| `company`     | Company name (display text)                                  |
| `company_id`  | FK into `companies.company_id` (NULL if no profile matched)  |
| `url`         | Listing URL                                                  |
| `logo_url`    | Company logo image URL                                       |
| `posted_text` | Raw Bulgarian post date (e.g. `25 юни`)                      |
| `posted_date` | Parsed ISO date (`YYYY-MM-DD`)                              |
| `locations`   | Comma-joined city/location badges                           |
| `work_model`  | `Remote` / `Hybrid` / `On-site` (or NULL)                   |
| `skills`      | Comma-joined tech-stack skills                              |
| `is_premium`  | `1` if the listing is a premium/featured card               |
| `categories`  | Comma-joined category slugs the job appeared in             |
| `first_seen`  | Timestamp first scraped                                      |
| `last_seen`   | Timestamp last seen in a crawl                              |

List fields are stored comma-joined so you can filter with `LIKE`.

Table `companies`:

| Column             | Notes                                                  |
| ------------------ | ----------------------------------------------------- |
| `company_id`       | Primary key (dev.bg company id)                       |
| `name`             | Display name (matches `jobs.company`)                 |
| `slug`             | dev.bg company slug                                   |
| `url`              | Company profile URL                                   |
| `logo_url`         | Company logo image URL                                |
| `employees_global` | Total employees worldwide                             |
| `employees_bg`     | Employees in Bulgaria                                 |
| `employees_it_bg`  | Employees in IT departments in Bulgaria              |
| `founded_year`     | Year the company was founded                          |
| `office_bg_since`  | Year the Bulgarian office opened                      |
| `offices_bg`       | Bulgarian office city/cities (text)                  |
| `first_seen`       | Timestamp first scraped                               |
| `last_seen`        | Timestamp last seen in a crawl                        |

Fields that a company hasn't filled in on dev.bg are stored as `NULL`.
Recruitment agencies that post on behalf of others have no profile and won't
appear here, so their jobs keep `company_id = NULL`.

## Example filter queries

```sql
-- Count everything
SELECT COUNT(*) FROM jobs;

-- Remote Java jobs
SELECT title, company FROM jobs
WHERE skills LIKE '%Java%' AND work_model = 'Remote';

-- Jobs mentioning Python, newest first
SELECT title, company, posted_date FROM jobs
WHERE skills LIKE '%Python%'
ORDER BY posted_date DESC;

-- Jobs in Sofia (city names are stored in Bulgarian/Cyrillic)
SELECT title, company FROM jobs WHERE locations LIKE '%София%';

-- Jobs that appear in multiple categories
SELECT title, categories FROM jobs WHERE categories LIKE '%,%';

-- Newly added jobs from the latest run
SELECT title, company, first_seen FROM jobs
ORDER BY first_seen DESC LIMIT 20;

-- Jobs at large companies (1000+ employees in Bulgaria)
SELECT j.title, c.name, c.employees_bg
FROM jobs j JOIN companies c ON j.company_id = c.company_id
WHERE c.employees_bg >= 1000
ORDER BY c.employees_bg DESC;

-- Jobs at small/startup employers (under 50 in Bulgaria)
SELECT j.title, c.name, c.employees_bg
FROM jobs j JOIN companies c ON j.company_id = c.company_id
WHERE c.employees_bg < 50
ORDER BY c.employees_bg;

-- Companies ranked by headcount in Bulgaria, with open-job counts
SELECT c.name, c.employees_bg, c.employees_global, COUNT(j.job_id) AS open_jobs
FROM companies c LEFT JOIN jobs j ON j.company_id = c.company_id
GROUP BY c.company_id
ORDER BY c.employees_bg DESC;
```

Run them with the `sqlite3` CLI:

```bash
sqlite3 devbg_jobs.db "SELECT title, company, locations, work_model, skills FROM jobs LIMIT 5;"
```

## Search API (`api.py`)

A small [FastAPI](https://fastapi.tiangolo.com) service that reads the same
SQLite database and lets you search it through **persisted filters**.

```bash
python -m pip install -r requirements.txt
uvicorn api:app --reload          # or: python api.py
```

Then open **http://127.0.0.1:8000/docs** to click around (interactive Swagger
UI). Point it at a different DB with the `DEVBG_DB` environment variable.

### Filters are a resource

A filter is a small tree of operations, stored in a `filters` table so it
persists. To search you only pass a filter's `id`. Four operations are
supported:

| Op         | Shape                                                            | Meaning                          |
| ---------- | --------------------------------------------------------------- | -------------------------------- |
| `CONTAINS` | `{"op":"CONTAINS","column":"skills","value":"Java"}`            | column contains the substring    |
| `NOT`      | `{"op":"NOT","child": <node>}`                                  | negate a single child            |
| `AND`      | `{"op":"AND","children":[<node>, ...]}`                         | all children must match          |
| `OR`       | `{"op":"OR","children":[<node>, ...]}`                          | any child must match             |

`CONTAINS` targets a specific column. Searches run against
`jobs LEFT JOIN companies`, so company columns are available too, exposed under
`company_*` names (e.g. `company_employees_bg`). Hit `GET /columns` for the full
list. Column names are validated against this whitelist and all values are bound
as SQL parameters, so requests can't inject SQL.

### Endpoints

| Method & path              | Description                                   |
| -------------------------- | --------------------------------------------- |
| `GET /columns`             | List searchable columns                       |
| `POST /filters`            | Create a filter (`{name, definition}`)        |
| `GET /filters`             | List all filters                              |
| `GET /filters/{id}`        | Get one filter                                |
| `PUT /filters/{id}`        | Replace a filter                              |
| `DELETE /filters/{id}`     | Delete a filter                               |
| `GET /search/{id}`         | Run a filter (`?limit=&offset=`)              |

### Example

```bash
# Create: Java jobs that are NOT on-site
curl -X POST http://127.0.0.1:8000/filters -H 'Content-Type: application/json' -d '{
  "name": "java-not-onsite",
  "definition": {
    "op": "AND",
    "children": [
      {"op": "CONTAINS", "column": "skills", "value": "Java"},
      {"op": "NOT", "child": {"op": "CONTAINS", "column": "work_model", "value": "On-site"}}
    ]
  }
}'

# Search with the returned id (e.g. 1)
curl "http://127.0.0.1:8000/search/1?limit=5"
```

## Notes

- Listings are server-rendered HTML — no browser/JS needed, just `requests` +
  BeautifulSoup.
- The crawler is deliberately sequential and polite (default 1.5s delay, browser
  User-Agent, retry/backoff on 429/5xx) to stay under Cloudflare's radar.
- Salary and full job descriptions live on detail pages and are **out of scope**
  for v1 — only listing-card data is collected.
- Re-running updates `last_seen` and refreshes fields while preserving
  `first_seen`, so the database tracks the job board over time.
