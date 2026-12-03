import requests
from bs4 import BeautifulSoup
import pandas as pd
import re
import time
from typing import List, Dict, Optional
from urllib.parse import urljoin, urlparse
import sys

def build_sailor_url(sailor_name: str, base_url: str) -> str:
    cleaned = sailor_name.strip().lower().replace(" ", "-")
    return f"{base_url}{cleaned}/"

def _cell_text(td) -> str:
    """Cell text, preferring the linked value inside placement containers"""
    span = td.find("span", class_="sailor-placement-container")
    if span and span.find("a"):
        return span.find("a").get_text(strip=True)
    a = td.find("a")
    if a:
        return a.get_text(strip=True)
    return td.get_text(strip=True)

def _cell_href(td) -> str:
    """The cell's link target, '' when the cell carries no link"""
    a = td.find("a")
    if a and a.has_attr("href"):
        return a["href"].strip()
    return ""

# TechScore paths lead with the season: /f24/nickerson/, /s26/central-fleet-race/
_SEASON_PATH_RE = re.compile(r"^/?([fs])(\d{2})/", re.IGNORECASE)

def _season_code_from_href(href: str) -> Optional[str]:
    """
    '/s26/central-fleet-race/' -> 's26'. The sailor pages print dates with
    no year ('Apr 20'), so the regatta link is the only per-row carrier of
    the year. None when the href isn't a seasoned regatta path.
    """
    if not href:
        return None
    match = _SEASON_PATH_RE.match(urlparse(href).path)
    if not match:
        return None
    return f"{match.group(1).lower()}{match.group(2)}"

def _header_columns(table) -> Dict[str, int]:
    """Map lowercased header names to column indices for one table"""
    header_row = None
    thead = table.find("thead")
    if thead:
        header_row = thead.find("tr")
    if header_row is None:
        first = table.find("tr")
        if first and first.find("th"):
            header_row = first
    if header_row is None:
        return {}
    return {cell.get_text(strip=True).lower(): idx
            for idx, cell in enumerate(header_row.find_all(["th", "td"]))}

def _find_col(headers: Dict[str, int], *wanted) -> Optional[int]:
    for name, idx in headers.items():
        for want in wanted:
            if want in name:
                return idx
    return None

def _normalize_position(text: str):
    """
    'Skipper', 'Crew', 'Skipper (A)' etc. -> (position, embedded division).
    The sailor page is per-sailor, so the value is the scraped sailor's own.
    """
    if not text:
        return None, None
    stripped = text.strip()
    low = stripped.lower()
    if low.startswith("skipper"):
        position = "Skipper"
    elif low.startswith("crew"):
        position = "Crew"
    else:
        position = stripped[:20]
    match = re.search(r"(?<![A-Za-z])([A-Da-d])(?![A-Za-z])", stripped)
    division = f"{match.group(1).upper()} Div" if match else None
    return position, division

_POSITION_CELL_RE = re.compile(r"^(skipper|crew)s?\b", re.IGNORECASE)

# A finish cell is exactly 'N/M', optionally with a division: '21/32 (B Div)'.
# fullmatch keeps dates like 4/5/2025 from qualifying.
_FINISH_RE = re.compile(r"^\d+\s*/\s*\d+\s*(?:\([^)]{1,20}\))?$")

# Numeric date (10/12/2024, 24-10-05) or month name followed by a day number
_DATE_HINT_RE = re.compile(
    r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})"
    r"|(\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b)",
    re.IGNORECASE)

def _find_finish_cell(cell_texts):
    for text in reversed(cell_texts):  # the finish normally sits at the end
        stripped = (text or "").strip()
        if stripped and _FINISH_RE.fullmatch(stripped):
            return stripped
    return ""

def _find_date_cell(cell_texts):
    for text in cell_texts[1:]:  # cell 0 is the regatta name
        stripped = (text or "").strip()
        if not stripped or _FINISH_RE.fullmatch(stripped) or _POSITION_CELL_RE.match(stripped):
            continue
        if _DATE_HINT_RE.search(stripped):
            return stripped
    return ""

def _find_position_cell(cell_texts):
    """
    The live sailor pages carry the role as a bare 'Skipper'/'Crew' cell
    with no usable column header, so scan the row for it (skipping the
    regatta-name cell, which could itself start with 'Crew ...').
    """
    for text in cell_texts[1:]:
        stripped = (text or "").strip()
        if stripped and len(stripped) <= 20 and _POSITION_CELL_RE.match(stripped):
            return stripped
    return ""

def _division_from_result(place_text):
    """Finish cells read like '21/32 (B Div)'; the division rides in the parens"""
    if not place_text:
        return None
    match = re.search(r"\(([^)]{1,20})\)", place_text)
    if not match:
        return None
    division = match.group(1).strip()
    if re.fullmatch(r"[A-Da-d]", division):
        division = f"{division.upper()} Div"
    return division

def scrape_regattas_from_page(url: str) -> pd.DataFrame:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    # post-redirect URL, so relative regatta hrefs resolve
    return parse_regattas_html(resp.text, resp.url)


def parse_regattas_html(html: str, page_url: str) -> pd.DataFrame:
    """The regatta rows on one sailor page (split from the fetch so a caller
    can look at the HTTP status before parsing)"""
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table", class_="participation-table")
    records = []

    for table in tables:
        # Locate columns by header name; the HS and college sites don't
        # share an exact layout. Fall back to the historical fixed
        # positions when a header is missing.
        headers = _header_columns(table)
        regatta_col = _find_col(headers, "regatta", "name")
        date_col = _find_col(headers, "date")
        position_col = _find_col(headers, "position", "role")
        division_col = _find_col(headers, "division", "div")
        place_col = _find_col(headers, "finish", "place", "result")

        tbody = table.find("tbody")
        if not tbody:
            continue
        rows = tbody.find_all("tr", class_=["row0", "row1"])
        for row in rows:
            cells = row.find_all("td")
            if len(cells) < 5:
                continue

            cell_texts = [_cell_text(td) for td in cells]

            def idx_at(col, fallback):
                return col if col is not None and col < len(cells) else fallback

            def cell_at(col, fallback):
                idx = idx_at(col, fallback)
                if idx is None:
                    return ""
                return cell_texts[idx]

            regatta_idx = idx_at(regatta_col, 0)
            regatta_name = cell_at(regatta_col, 0)

            # The regatta cell links to /<season>/<slug>/, which is where the
            # year comes from -- the date cell itself has none. Read it here
            # and not from the finish cell, whose href sometimes points at a
            # division page or a full-scores anchor instead.
            regatta_href = _cell_href(cells[regatta_idx]) if regatta_idx is not None else ""
            season_code = _season_code_from_href(regatta_href)
            regatta_link = urljoin(page_url, regatta_href) if regatta_href else None

            # Headers first; when absent or not matching, detect cells by
            # their content -- fixed indices misfire on the live headerless
            # layout (the old cells[-3] "date" was the position cell)
            place_text = cell_at(place_col, None)
            if not (place_text and _FINISH_RE.fullmatch(place_text.strip())):
                place_text = _find_finish_cell(cell_texts) or cell_at(place_col, -1)

            date_text = cell_at(date_col, None)
            if not (date_text and _DATE_HINT_RE.search(date_text)):
                date_text = _find_date_cell(cell_texts) or cell_at(date_col, -3)

            position_text = cell_at(position_col, None)
            if not position_text:
                position_text = _find_position_cell(cell_texts)

            division_text = cell_at(division_col, None)

            position, embedded_division = _normalize_position(position_text)

            # Division priority: '(B Div)' inside the finish text (the live
            # format), then a labeled division column, then one embedded in
            # the position text
            division = (_division_from_result(place_text)
                        or division_text
                        or embedded_division)

            records.append({
                "Regatta": regatta_name,
                "Regatta_Link": regatta_link,
                # Named apart from roster_scraper's Season_Code, which means
                # the season a sailor was rostered in, not the regatta's
                "Regatta_Season": season_code,
                "Result": place_text,
                "Date": date_text,
                "Position": position,
                "Division": division
            })

    return pd.DataFrame(records, columns=["Regatta", "Regatta_Link", "Regatta_Season",
                                          "Result", "Date", "Position", "Division"])

def scrape_all_sites(name: str) -> pd.DataFrame:
    cleaned_name = name.replace(" ", "-").lower()
    sites = [
        ("HS", f"https://scores.hssailing.org/sailors/{cleaned_name}/"),
        ("College", f"https://scores.collegesailing.org/sailors/{cleaned_name}/")
    ]
    all_results = []
    for label, url in sites:
        try:
            df = scrape_regattas_from_page(url)
            if not df.empty:
                df["Source"] = label
                all_results.append(df)
        except:
            continue

    if not all_results:
        return pd.DataFrame()
    return pd.concat(all_results, ignore_index=True)

def expand_result_fields(df):
    df[["Place", "Total"]] = df["Result"].str.extract(r'(\d+)/(\d+)', expand=True)
    return df


# ---------------------------------------------------------------------------
# One site at a time, with an outcome
#
# scrape_all_sites above asks BOTH sites for every sailor and swallows every
# error, so "this sailor has no page", "the site was down" and "the request
# timed out" all look like "no results". That is fine for a one-off scrape
# but not for deciding that a sailor never needs scraping again. The
# functions below ask one site and say what happened.
#
# Both sites are static pages behind CloudFront (checked 2026-12-03): a
# sailor with no page answers 404 with a "Page not found" document, an
# existing sailor answers 200.
# ---------------------------------------------------------------------------

SAILOR_SITES = {
    "hs": ("HS", "https://scores.hssailing.org/sailors/"),
    "college": ("College", "https://scores.collegesailing.org/sailors/"),
}

PAGE_OK = "ok"            # 200: the page was read (it may list no regattas)
PAGE_MISSING = "missing"  # 404/410: this sailor has no page on this site
PAGE_ERROR = "error"      # anything else: unknown, try again another time

_MISSING_STATUS = (404, 410)
_RESULT_COLUMNS = ["Regatta", "Regatta_Link", "Regatta_Season", "Result", "Date",
                   "Position", "Division"]


def sailor_page_url(sailor_name: str, source: str) -> str:
    """Same slug rule as scrape_all_sites, so both paths ask for the same page"""
    cleaned_name = sailor_name.replace(" ", "-").lower()
    return f"{SAILOR_SITES[source][1]}{cleaned_name}/"


def scrape_sailor_site(sailor_name: str, source: str, timeout: int = 30,
                       retries: int = 2, sleep=time.sleep):
    """
    One sailor's page on ONE site ('hs' or 'college').

    Returns (status, results_df, detail): status is PAGE_OK, PAGE_MISSING or
    PAGE_ERROR; detail is a short reason ('200', '404', 'HTTP 503',
    'ConnectTimeout', ...). Transient failures (network errors, 5xx, 429,
    403) are retried before giving up with PAGE_ERROR. Never raises.
    """
    label, _ = SAILOR_SITES[source]
    url = sailor_page_url(sailor_name, source)
    empty = pd.DataFrame(columns=_RESULT_COLUMNS)
    detail = "no attempt"

    for attempt in range(retries + 1):
        if attempt:
            sleep(attempt)  # 1s, then 2s
        try:
            resp = requests.get(url, timeout=timeout)
        except requests.exceptions.RequestException as e:
            detail = type(e).__name__
            continue
        if resp.status_code == 200:
            try:
                df = parse_regattas_html(resp.text, resp.url)
            except Exception as e:  # a page we cannot read is not "no results"
                return PAGE_ERROR, empty, f"parse {type(e).__name__}"
            if not df.empty:
                df["Source"] = label
            return PAGE_OK, df, "200"
        if resp.status_code in _MISSING_STATUS:
            return PAGE_MISSING, empty, str(resp.status_code)
        detail = f"HTTP {resp.status_code}"

    return PAGE_ERROR, empty, detail


def scrape_batch_sailors_for_source(sailors_df: pd.DataFrame, source: str, delay: float = 0.5,
                                    offset: int = 0, total: Optional[int] = None,
                                    sleep=time.sleep):
    """
    scrape_batch_sailors for one site, reporting what happened to each sailor.

    Args:
        sailors_df: DataFrame with 'Sailor_Name' and optionally 'School'
        source: 'hs' or 'college'
        offset/total: only for the progress lines, when this batch is part
            of a larger run

    Returns:
        (results_df, outcomes): results_df has the same columns
        scrape_batch_sailors produces (empty DataFrame when nothing was
        found); outcomes is a list of (sailor_name, status, detail), one per
        input row, in order.
    """
    all_results = []
    outcomes = []
    total = total if total is not None else len(sailors_df)

    for position, (_, row) in enumerate(sailors_df.iterrows(), 1):
        sailor_name = row["Sailor_Name"]
        school = row.get("School", None)
        number = offset + position

        status, results, detail = scrape_sailor_site(sailor_name, source, sleep=sleep)
        outcomes.append((sailor_name, status, detail))

        if status == PAGE_ERROR:
            print(f"✗ [{number}/{total}] {sailor_name}: Error - {detail}")
        elif results.empty:
            reason = "no page" if status == PAGE_MISSING else "page lists no regattas"
            print(f"- [{number}/{total}] {sailor_name}: No results found ({reason})")
        else:
            results = results.copy()
            results["Sailor_Name"] = sailor_name
            results["School"] = school
            all_results.append(results)
            print(f"✓ [{number}/{total}] {sailor_name}: {len(results)} regattas")

        # Be polite to the server
        sleep(delay)

    if not all_results:
        return pd.DataFrame(), outcomes

    final_df = pd.concat(all_results, ignore_index=True)
    final_df = expand_result_fields(final_df)
    return final_df, outcomes

def scrape_sailor_with_metadata(sailor_name: str, school: str = None, season: str = None, year: str = None) -> Dict:
    """
    Scrape a sailor's results and include metadata

    Returns:
        Dictionary with sailor info and results DataFrame
    """
    results_df = scrape_all_sites(sailor_name)

    return {
        "sailor_name": sailor_name,
        "school": school,
        "season": season,
        "year": year,
        "results_df": results_df,
        "num_regattas": len(results_df) if not results_df.empty else 0
    }

def scrape_batch_sailors(sailors_df: pd.DataFrame, delay: float = 0.5, save_interval: int = 50) -> pd.DataFrame:
    """
    Scrape results for a batch of sailors from a DataFrame

    Args:
        sailors_df: DataFrame with at least 'Sailor_Name' column
        delay: Seconds to wait between requests (be polite to server)
        save_interval: Save progress every N sailors

    Returns:
        DataFrame with all results
    """
    all_results = []
    total_sailors = len(sailors_df)

    print(f"Starting batch scrape for {total_sailors} sailors...")
    print("-" * 60)

    for idx, row in sailors_df.iterrows():
        sailor_name = row["Sailor_Name"]
        school = row.get("School", None)
        season = row.get("Season", None)
        year = row.get("Year", None)

        try:
            sailor_data = scrape_sailor_with_metadata(sailor_name, school, season, year)

            if not sailor_data["results_df"].empty:
                # Add metadata to results
                results = sailor_data["results_df"].copy()
                results["Sailor_Name"] = sailor_name
                results["School"] = school
                results["Roster_Season"] = season
                results["Roster_Year"] = year

                all_results.append(results)

                print(f"✓ [{idx+1}/{total_sailors}] {sailor_name}: {sailor_data['num_regattas']} regattas")
            else:
                print(f"- [{idx+1}/{total_sailors}] {sailor_name}: No results found")

           

        except Exception as e:
            print(f"✗ [{idx+1}/{total_sailors}] {sailor_name}: Error - {e}")

        # Be polite to the server
        time.sleep(delay)

    print("-" * 60)

    if not all_results:
        print("No results found for any sailors.")
        return pd.DataFrame()

    final_df = pd.concat(all_results, ignore_index=True)
    final_df = expand_result_fields(final_df)

    print(f"Scraping complete! Found {len(final_df)} total regatta results")

    return final_df

def load_rosters_csv(filepath: str = "rosters.csv") -> pd.DataFrame:
    """Load rosters from CSV file"""
    try:
        df = pd.read_csv(filepath)
        print(f"Loaded {len(df)} sailor records from {filepath}")

        # Remove duplicates - keep first occurrence of each sailor
        unique_df = df.drop_duplicates(subset=["Sailor_Name"], keep="first")

        if len(unique_df) < len(df):
            print(f"Removed {len(df) - len(unique_df)} duplicate sailor entries")
            print(f"Unique sailors to scrape: {len(unique_df)}")

        return unique_df
    except Exception as e:
        print(f"Error loading {filepath}: {e}")
        return pd.DataFrame()

if __name__ == "__main__":
    # Load rosters
    rosters_df = load_rosters_csv("rosters.csv")

    if rosters_df.empty:
        print("Error: No rosters loaded. Please run roster_scraper.py first.")
        sys.exit(1)

    # Scrape all sailors
    results_df = scrape_batch_sailors(rosters_df, delay=0.5, save_interval=50)

    if not results_df.empty:
        # Save final results
        output_file = "all_sailor_results.csv"
        results_df.to_csv(output_file, index=False)
        print(f"\nAll results saved to {output_file}")

        print(f"\nFinal Summary:")
        print(f"Total regatta results: {len(results_df)}")
        print(f"Unique sailors with results: {results_df['Sailor_Name'].nunique()}")
        print(f"Unique regattas: {results_df['Regatta'].nunique()}")
        print(f"\nResults by source:")
        print(results_df["Source"].value_counts())

        # Show some statistics
        if "Place" in results_df.columns:
            results_df["Place"] = pd.to_numeric(results_df["Place"], errors="coerce")
            print(f"\nPlacement statistics:")
            print(results_df["Place"].describe())
    else:
        print("No results were found.")
