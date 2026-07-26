# CMS Data Auto-Downloader

A modular, production-ready **Streamlit** application that automatically downloads
the newest monthly dataset published on a government webpage — on a schedule you
choose — and saves it locally as a validated CSV.

It ships configured for the CMS **Monthly Enrollment by Contract/Plan/State/County**
page, but is designed so *any* similar monthly-dataset site can be added by
changing the URL or plugging in a new parser.

Default target:

```
https://www.cms.gov/data-research/statistics-trends-and-reports/medicare-advantagepart-d-contract-and-enrollment-data/monthly-enrollment-contract/plan/state/county
```

---

## Features

- **Scheduled downloads** via APScheduler running in the background — the UI never freezes.
- **Intelligent "newest dataset" detection** — no hardcoded filenames. Reads month names, publication periods (`2026-06`), CSV/ZIP links, tables and anchor tags, then sorts by newest year/month.
- **Playwright (Chromium)** page rendering — handles redirects, dynamic and JavaScript-rendered content. Falls back to `requests` if Playwright is unavailable.
- **Fast downloads** via `requests` (browser used only for page interaction).
- **ZIP-aware**: extracts the primary CSV from the CMS `.zip` bundle automatically.
- **Canonical naming**: `CMS_State_County_Enrollment_YYYY_MM.csv`.
- **CSV validation** with pandas: existence, non-zero size, load check, row/column counts, column names, first-10-row preview.
- **Duplicate / auto-update detection**: skips re-downloading a month you already have (toggleable).
- **Robust error handling** with 3× retries and exponential backoff (site down, 404/500, timeouts, no link, corrupt CSV, Playwright failure, permission denied).
- **Live status line + scrolling log window**; full `logs/automation.log` with timestamps.
- **Dashboard**: total downloads, success rate, average duration, last download time & file.
- **Download history** table (date, time, filename, status, duration).
- **Settings panel**: retry count, timeout, headless mode, browser engine, log level, auto-overwrite.
- **Optional email (SMTP) notifications** on completion.
- **Manual "Download Now"** button (no scheduling required).
- **Extensible parser interface** (`CMSParser`, `GenericMonthlyParser`; add `FDAParser`, `CDCParser`, `VAParser`, …).

---

## Project structure

```
cms_downloader/
├── app.py            # Streamlit UI (all sections, dashboard, history, settings)
├── scheduler.py      # APScheduler background manager + job orchestration + email
├── downloader.py     # download → extract → rename → validate pipeline
├── parser.py         # Playwright rendering + parser interface + CMSParser
├── utils.py          # URL validation, filename sanitising, month parsing, retries, history
├── config.py         # all configurable settings
├── logger.py         # logging setup + in-memory ring buffer for the live UI log
├── requirements.txt
├── README.md
├── downloads/        # (placeholder) default runtime output is ~/Downloads/CMS_Data
└── logs/             # automation.log + download_history.json
```

---

## Installation

### 1. Prerequisites
- Python **3.12+**

### 2. Create and activate a virtual environment

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install requirements
```bash
pip install -r requirements.txt
```

### 4. Install the Playwright browser binaries
```bash
playwright install
```
(You only need Chromium; `playwright install chromium` also works.)

### 5. Run the app
From the **project root** (the folder that contains `cms_downloader/`):
```bash
streamlit run cms_downloader/app.py
```
Streamlit opens the app in your browser (usually http://localhost:8501).

---

## Scheduling a download

1. **Website** – keep the default CMS URL or paste another supported page.
2. **Schedule** – pick the date and time to run.
3. **Download Folder** – accept the default (`Downloads/CMS_Data`) or type a path; it is created automatically.
4. **File Type** – choose `CSV` (Excel/ZIP are reserved for future parsers).
5. Click **🚀 Start Scheduled Download**.

The status line shows `Waiting for scheduled time…` and a countdown. When the
time arrives the bot opens the page, finds the newest month, downloads and
extracts the CSV, validates it, and shows a preview. Leave the tab open so the
background scheduler keeps running.

To download immediately, click **⬇️ Download Now**. To drop a pending job,
click **✖ Cancel**.

---

## How "newest dataset" detection works

1. Playwright renders the listing page (JS included).
2. `CMSParser` scans every anchor for the `monthly-enrollment-cpsc-YYYY-MM` pattern, parses the year/month, and picks the highest `(year, month)`.
3. It opens that month's detail page and reads the **Downloads** section to find the real `.zip` link.
4. `requests` streams the ZIP; the largest CSV member is extracted and renamed to `CMS_State_County_Enrollment_YYYY_MM.csv`.
5. pandas validates it and reports rows/columns/preview.

Nothing is hardcoded to a specific month — each run always resolves the latest
available dataset and only downloads if it is newer than what you already have.

---

## Adding another website (extensibility)

Create a subclass of `BaseParser` in `parser.py`:

```python
class FDAParser(BaseParser):
    name = "fda"
    hosts = ["fda.gov", "www.fda.gov"]

    def find_latest_dataset(self, listing_html, base_url):
        ...  # return the newest Dataset

    def extract_download_url(self, detail_html, dataset, base_url):
        ...  # return the direct file URL
```

Register it:

```python
PARSER_REGISTRY[FDAParser.name] = FDAParser
```

Add the host to `config.ALLOWED_HOSTS`. `get_parser()` auto-selects a parser by
hostname, so no other code changes are needed. For simple sites where the file
link is on the listing page itself, `GenericMonthlyParser` often works with no
new code — just point the URL at it.

---

## Configuration

Edit `config.py` (or use the in-app **Settings** sidebar) for:

| Setting | Meaning | Default |
|---|---|---|
| `timeout` | Per-navigation / request timeout (s) | 60 |
| `retries` | Retry attempts on failure | 3 |
| `retry_backoff` | Base seconds for exponential backoff | 3.0 |
| `headless` | Run Chromium without a window | True |
| `browser_type` | `chromium` / `firefox` / `webkit` | chromium |
| `log_level` | DEBUG/INFO/WARNING/ERROR | INFO |
| `auto_overwrite` | Re-download even if the month exists | False |
| `download_dir` | Output folder | `~/Downloads/CMS_Data` |
| `ALLOWED_HOSTS` | URL allow-list (security) | CMS/FDA/CDC/VA |

---

## Email notifications (optional)

Open the sidebar → **Email notifications**, tick *Enable*, and fill in SMTP host,
port, username/password, from and to addresses. A summary email is sent after
each run. Email failures never abort a download.

---

## Logs & history

- `logs/automation.log` — full, timestamped log (rotating, 5 backups).
- In-app **Logs** panel — live tail of recent lines.
- `logs/download_history.json` — machine-readable history powering the dashboard/history table.

---

## Troubleshooting

**`playwright` errors / "Executable doesn't exist"**
Run `playwright install` (or `playwright install chromium`) inside the activated venv.

**The page loads but no dataset is found**
The site layout may have changed, or a firewall is blocking the browser. Set
**Log level = DEBUG** in the sidebar and re-run; the log shows how many links
were scanned. The app also falls back to `requests` rendering automatically.

**`Host '…' is not in the allow-list`**
Add the hostname to `ALLOWED_HOSTS` in `config.py`.

**Permission denied when saving**
Choose a download folder your user can write to (the default `~/Downloads/CMS_Data` is safe).

**Downloads don't run after I close the tab**
The scheduler lives in the Streamlit process. Keep the browser tab (and the
`streamlit run` process) open until the scheduled time.

**Corrupt / unreadable CSV**
The validator raises and the run is marked `error`; check the log for the
offending file. Enable `auto_overwrite` and re-run to replace it.

**Firewall / headless issues**
Try unticking **Headless browser** in Settings to watch the browser, or switch
the browser engine to `firefox`.

---

## Command recap

```bash
pip install -r requirements.txt
playwright install
streamlit run cms_downloader/app.py
```

---

## Notes on responsible use

This tool automates access to publicly published government datasets. Please
respect each site's terms of use and avoid aggressive scheduling. Downloads use
a single streamed request per run.
