#!/usr/bin/env python3
"""
Eurex Daily Statistics Scraper
================================
Downloads all daily statistics XLS files from:
  https://www.eurex.com/ex-en/data/statistics/trading-statistics
and collates them into a single CSV file going back up to --days days.

Usage:
    python scraper.py
    python scraper.py --days 365 --output eurex_daily_stats.csv
    python scraper.py --downloads-dir ./raw --output combined.csv

Dependencies:
    pip install -r requirements.txt
"""

import argparse
import logging
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
STATS_PAGE_URL = "https://www.eurex.com/ex-en/data/statistics/trading-statistics"
BASE_URL = "https://www.eurex.com"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Step 1 — Discover file URLs from the statistics page
# ---------------------------------------------------------------------------
def fetch_file_urls_requests(session: requests.Session) -> list[str]:
    """
    Try to get dailystat XLS URLs using plain requests + BeautifulSoup.
    Returns a (possibly empty) list of absolute URLs.
    """
    log.info("Fetching statistics page with requests...")
    try:
        resp = session.get(STATS_PAGE_URL, headers=BROWSER_HEADERS, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.warning("requests fetch failed: %s", exc)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    return _extract_dailystat_links(soup)


def fetch_file_urls_playwright() -> list[str]:
    """
    Fallback: render the page with a headless browser via Playwright,
    then extract dailystat links from the fully rendered DOM.
    Requires `playwright` to be installed and browsers fetched:
        pip install playwright && playwright install chromium
    """
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError:
        log.error(
            "playwright is not installed. "
            "Install it with: pip install playwright && playwright install chromium"
        )
        return []

    log.info("Falling back to Playwright (headless browser) ...")
    urls: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(STATS_PAGE_URL, wait_until="networkidle", timeout=60_000)
        # Give any lazy-loaded content a moment to appear
        page.wait_for_timeout(3_000)
        html = page.content()
        browser.close()

    soup = BeautifulSoup(html, "html.parser")
    urls = _extract_dailystat_links(soup)
    return urls


def _extract_dailystat_links(soup: BeautifulSoup) -> list[str]:
    """Parse a BeautifulSoup document and return all absolute dailystat XLS URLs."""
    urls = []
    for tag in soup.find_all("a", href=True):
        href: str = tag["href"]
        if "dailystat" in href and href.endswith(".xls"):
            full = href if href.startswith("http") else BASE_URL + href
            urls.append(full)
    log.info("Found %d dailystat link(s) in page HTML", len(urls))
    return urls


def discover_file_urls() -> list[str]:
    """
    Return all dailystat XLS URLs found on the statistics page.
    Tries plain requests first; falls back to Playwright if the page
    appears to be fully JavaScript-rendered (i.e. no links found).
    """
    session = requests.Session()
    urls = fetch_file_urls_requests(session)
    if not urls:
        log.info("No links found via requests — page likely needs JavaScript rendering.")
        urls = fetch_file_urls_playwright()
    if not urls:
        log.error(
            "Could not discover any download links.\n"
            "  • Ensure you can reach https://www.eurex.com from this machine.\n"
            "  • If the page requires JavaScript, install Playwright:\n"
            "      pip install playwright && playwright install chromium"
        )
    return urls


# ---------------------------------------------------------------------------
# Step 2 — Filter to the requested date range
# ---------------------------------------------------------------------------
def filter_by_date(urls: list[str], days: int) -> list[str]:
    """Keep only URLs whose embedded date is within the last *days* days."""
    cutoff = datetime.now() - timedelta(days=days)
    kept = []
    for url in urls:
        m = re.search(r"dailystat_(\d{8})", url)
        if not m:
            continue
        file_date = datetime.strptime(m.group(1), "%Y%m%d")
        if file_date >= cutoff:
            kept.append(url)
    kept.sort()
    log.info(
        "Kept %d/%d file(s) within the last %d days (since %s)",
        len(kept),
        len(urls),
        days,
        cutoff.strftime("%Y-%m-%d"),
    )
    return kept


# ---------------------------------------------------------------------------
# Step 3 — Download files
# ---------------------------------------------------------------------------
def download_file(url: str, dest_dir: Path, session: requests.Session) -> Path | None:
    """
    Download *url* into *dest_dir*. Skips if the file already exists.
    Returns the local Path, or None on failure.
    """
    filename = re.search(r"dailystat_\d{8}\.xls", url)
    if not filename:
        log.warning("Could not parse filename from URL: %s", url)
        return None
    filepath = dest_dir / filename.group(0)

    if filepath.exists():
        log.debug("Already downloaded: %s", filepath.name)
        return filepath

    try:
        resp = session.get(url, headers=BROWSER_HEADERS, timeout=60, stream=True)
        resp.raise_for_status()
        with open(filepath, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                fh.write(chunk)
        log.info("Downloaded: %s", filepath.name)
    except requests.RequestException as exc:
        log.error("Failed to download %s: %s", url, exc)
        return None

    return filepath


def download_all(urls: list[str], dest_dir: Path, delay: float = 0.5) -> list[Path]:
    """Download all *urls* to *dest_dir* with a polite inter-request delay."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    paths = []
    for url in urls:
        path = download_file(url, dest_dir, session)
        if path:
            paths.append(path)
        time.sleep(delay)
    log.info("Downloaded %d file(s) to %s", len(paths), dest_dir)
    return paths


# ---------------------------------------------------------------------------
# Step 4 — Parse XLS files
# ---------------------------------------------------------------------------
def _date_from_filename(path: Path) -> str:
    m = re.search(r"dailystat_(\d{8})", path.name)
    if not m:
        return ""
    return datetime.strptime(m.group(1), "%Y%m%d").strftime("%Y-%m-%d")


def _find_header_row(df_raw: pd.DataFrame) -> int:
    """
    Heuristically find the first row that looks like a real header
    (i.e. the majority of cells are non-null strings, not numbers).
    Returns the row index (0-based).
    """
    for i, row in df_raw.iterrows():
        non_null = row.dropna()
        if len(non_null) >= 3:
            string_count = sum(isinstance(v, str) for v in non_null)
            if string_count / len(non_null) >= 0.5:
                return int(i)
    return 0  # fall back to first row


def parse_xls(path: Path) -> pd.DataFrame | None:
    """
    Parse a single Eurex dailystat XLS file and return a tidy DataFrame.
    Adds a 'date' column derived from the filename.
    Tries every sheet and returns data from the first sheet with rows.
    """
    date_str = _date_from_filename(path)
    try:
        xl = pd.ExcelFile(path, engine="xlrd")
    except Exception as exc:
        log.error("Cannot open %s: %s", path.name, exc)
        return None

    for sheet_name in xl.sheet_names:
        try:
            raw = pd.read_excel(xl, sheet_name=sheet_name, header=None)
        except Exception as exc:
            log.warning("  Sheet '%s' unreadable: %s", sheet_name, exc)
            continue

        if raw.empty:
            continue

        header_row = _find_header_row(raw)
        df = pd.read_excel(xl, sheet_name=sheet_name, header=header_row)
        df = df.dropna(how="all")

        if df.empty:
            continue

        # Clean up column names
        df.columns = [str(c).strip() for c in df.columns]

        # Add metadata columns
        df.insert(0, "date", date_str)
        if len(xl.sheet_names) > 1:
            df.insert(1, "sheet", str(sheet_name))

        log.debug("  Parsed sheet '%s': %d rows × %d cols", sheet_name, len(df), len(df.columns))
        return df  # return first sheet with data

    log.warning("No usable data found in %s", path.name)
    return None


# ---------------------------------------------------------------------------
# Step 5 — Combine and save
# ---------------------------------------------------------------------------
def combine_and_save(paths: list[Path], output: Path) -> None:
    """Parse every XLS file, concatenate, and write to *output* CSV."""
    frames = []
    for path in paths:
        df = parse_xls(path)
        if df is not None:
            frames.append(df)

    if not frames:
        log.error("No data parsed — nothing to save.")
        sys.exit(1)

    combined = pd.concat(frames, ignore_index=True, sort=False)
    combined.to_csv(output, index=False)
    log.info(
        "Saved %d rows × %d columns → %s",
        len(combined),
        len(combined.columns),
        output,
    )


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Download and collate Eurex daily statistics into a single CSV."
    )
    p.add_argument(
        "--days",
        type=int,
        default=365,
        help="How many calendar days back to collect (default: 365).",
    )
    p.add_argument(
        "--output",
        type=Path,
        default=Path("eurex_daily_stats.csv"),
        help="Output CSV file path (default: eurex_daily_stats.csv).",
    )
    p.add_argument(
        "--downloads-dir",
        type=Path,
        default=Path("downloads"),
        help="Directory to cache downloaded XLS files (default: downloads/).",
    )
    p.add_argument(
        "--delay",
        type=float,
        default=0.5,
        help="Seconds to wait between downloads (default: 0.5).",
    )
    p.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable DEBUG logging.",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # 1. Discover
    all_urls = discover_file_urls()
    if not all_urls:
        sys.exit(1)

    # 2. Filter
    urls = filter_by_date(all_urls, args.days)
    if not urls:
        log.error("No files found within the requested date range.")
        sys.exit(1)

    # 3. Download
    paths = download_all(urls, args.downloads_dir, delay=args.delay)
    if not paths:
        log.error("No files downloaded successfully.")
        sys.exit(1)

    # 4+5. Parse and save
    combine_and_save(paths, args.output)


if __name__ == "__main__":
    main()
