"""
Integration layer: Uses user's proven scrapers and stores results in database
"""
import os
import pandas as pd
from datetime import date, datetime
import time
import logging
import re

# Import user's proven scrapers
import school_scraper
import roster_scraper
import scraper_v2

# Import database models
from models import db, SailorName, HSResult, CollegeResult, School

from dateutil import parser as dateutil_parser

from scraper_logging import db_log as _db_log, attach_db_log_handler

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _attach_db_log_handler():
    """Attach the shared DB handler once; call from inside an app context."""
    attach_db_log_handler(logger)


# Sentinel year: dateutil fills missing fields from the default, so a parsed
# year of 1900 means the site's date text carried no year and can't be trusted
_DATE_DEFAULT = datetime(1900, 1, 1)

# The yearless shape the sailor pages actually print: 'Apr 20', 'Mar 06'.
# Gating the season-code fallback on this keeps a bare numeric range like
# '4-5' from being handed a year it can't justify.
_MONTH_DAY_RE = re.compile(
    r'^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})$',
    re.IGNORECASE)

_SEASON_CODE_RE = re.compile(r'^([fs])(\d{2})$', re.IGNORECASE)


def _year_for_season(season_code, month):
    """
    TechScore season codes sit inside one calendar year: f24 runs Sep-Dec
    2024, s26 runs Feb-Jun 2026. The only realistic wrap is a fall regatta
    sailed in the new year, which belongs to the following one.
    """
    if not season_code:
        return None
    match = _SEASON_CODE_RE.match(str(season_code).strip())
    if not match:
        return None
    year = 2000 + int(match.group(2))
    if match.group(1).lower() == 'f' and month <= 6:
        year += 1
    return year


def _parse_regatta_date(value, season_code=None):
    """
    Parse the regatta date text from a sailor page; None if unparseable.

    season_code comes from the regatta link (/s26/...) and supplies the year
    for the yearless dates the sailor pages print.
    """
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    s = str(value).strip()
    if not s:
        return None

    # Exact formats on the full string first (before any range handling,
    # which would corrupt ISO dates)
    for fmt in ('%m/%d/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass

    # Range collapsed to its start ("Oct 4-5, 2024" -> "Oct 4, 2024"), then
    # the left side of a full range like "10/4/2024-10/5/2024", then the raw
    # string last -- dateutil misreads a bare range like "4-5" as a year
    candidates = []
    collapsed = re.sub(r'(\d)\s*[-–]\s*\d+', r'\1', s)
    if collapsed != s:
        candidates.append(collapsed)
    for sep in ('-', '–'):
        left = s.split(sep)[0].strip()
        if left and left != s and left not in candidates:
            candidates.append(left)
    candidates.append(s)

    for candidate in candidates:
        try:
            return datetime.strptime(candidate, '%m/%d/%Y').date()
        except ValueError:
            pass
        # Without an explicit 4-digit year dateutil invents one (from a
        # range like "4-5" or today's date), so don't trust the result --
        # unless the regatta link gave us a season to take the year from
        if not re.search(r'\d{4}', candidate):
            season_year = None
            if _MONTH_DAY_RE.match(candidate):
                try:
                    month_day = dateutil_parser.parse(candidate, default=_DATE_DEFAULT)
                except (ValueError, OverflowError):
                    continue
                season_year = _year_for_season(season_code, month_day.month)
            if season_year is None:
                continue
            return date(season_year, month_day.month, month_day.day)
        try:
            parsed = dateutil_parser.parse(candidate, default=_DATE_DEFAULT)
            if parsed.year != _DATE_DEFAULT.year:
                return parsed.date()
        except (ValueError, OverflowError):
            continue

    logger.warning(f"Could not parse regatta date '{s}' (season {season_code or 'unknown'})")
    return None


def store_schools_in_db(schools_df: pd.DataFrame, source_type: str):
    """Store schools from DataFrame into database"""
    for idx, row in schools_df.iterrows():
        # Check if already exists
        school = School.query.filter_by(
            url_slug=row['URL_Slug'],
            source=source_type
        ).first()

        if not school:
            school = School(
                name=row['School_Name'],
                district=row.get('District', ''),
                source=source_type,
                url_slug=row['URL_Slug'],
                full_url=row.get('Full_URL', '')
            )
            db.session.add(school)
        else:
            if not school.district and row.get('District'):
                school.district = row['District']
            school.updated_at = datetime.utcnow()

    db.session.commit()
    logger.info(f"Stored {len(schools_df)} schools in database")


def season_key(season_code):
    """
    Sort key that puts season codes in calendar order: s26 < f26 < s27.
    None for anything that is not a season code.
    """
    match = _SEASON_CODE_RE.match(str(season_code).strip()) if season_code else None
    if not match:
        return None
    return int(match.group(2)), 0 if match.group(1).lower() == 's' else 1


def note_roster_sighting(sailor, source_type, season_code):
    """
    Record that a sailor is on `source_type`'s roster for `season_code`.

    Only a NEWER season than the one on record changes anything: it becomes
    the sailor's roster season and, because they are racing again, any
    freeze on that site's results is lifted. Re-reading an old season's
    roster never moves a sailor backwards and never unfreezes anyone.
    Returns True when the record changed.
    """
    new_key = season_key(season_code)
    if new_key is None:
        return False
    attr = f'{source_type}_roster_season'
    current_key = season_key(getattr(sailor, attr))
    if current_key is not None and new_key <= current_key:
        return False
    setattr(sailor, attr, str(season_code).strip().lower())
    setattr(sailor, f'{source_type}_results_frozen', False)
    return True


def store_sailors_in_db(rosters_df: pd.DataFrame, source_type: str, season_code=None):
    """
    Store sailor names from DataFrame into database - optimized with batching.

    With `season_code`, every sailor in the DataFrame is also recorded as
    being on that season's roster (see note_roster_sighting); the results
    step uses that to decide who still needs scraping.
    """
    sailors_added = 0
    sailors_updated = 0
    batch_size = 10  # Commit every 10 sailors
    total_rows = len(rosters_df)

    logger.info(f"Processing {total_rows} sailor records...")

    # Get all existing sailor names in batches to avoid connection timeout
    all_normalized_names = [row['Sailor_Name'].lower().strip() for _, row in rosters_df.iterrows()]

    # Query in batches of 10 to prevent SSL timeout on large datasets
    existing_sailors = []
    query_batch_size = 10
    for i in range(0, len(all_normalized_names), query_batch_size):
        batch = all_normalized_names[i:i + query_batch_size]

        # Retry logic for transient connection issues
        max_retries = 3
        for attempt in range(max_retries):
            try:
                batch_results = SailorName.query.filter(
                    SailorName.name_normalized.in_(batch)
                ).all()
                existing_sailors.extend(batch_results)
                break
            except Exception as e:
                if attempt < max_retries - 1:
                    logger.warning(f"Query batch {i//query_batch_size + 1} failed (attempt {attempt + 1}/{max_retries}), retrying...")
                    db.session.rollback()  # Rollback failed transaction
                    continue
                else:
                    logger.error(f"Query batch {i//query_batch_size + 1} failed after {max_retries} attempts")
                    raise

        if (i + query_batch_size) % 500 == 0:  # Progress every 500
            logger.info(f"Queried {min(i + query_batch_size, len(all_normalized_names))}/{len(all_normalized_names)} sailors...")

    # Create lookup dict for fast access
    existing_dict = {s.name_normalized: s for s in existing_sailors}
    logger.info(f"Found {len(existing_dict)} existing sailors in database")

    # Process in batches
    for idx, row in rosters_df.iterrows():
        sailor_name = row['Sailor_Name']
        school = row.get('School', '')
        name_normalized = sailor_name.lower().strip()

        if name_normalized in existing_dict:
            # Update existing sailor
            sailor = existing_dict[name_normalized]

            if sailor.source != 'both':
                if (sailor.source == 'hs' and source_type == 'college') or \
                   (sailor.source == 'college' and source_type == 'hs'):
                    sailor.source = 'both'
                    sailors_updated += 1

            if not sailor.school:
                sailor.school = school
                sailors_updated += 1
        else:
            # Create new sailor
            sailor = SailorName(
                name=sailor_name.strip(),
                name_normalized=name_normalized,
                school=school,
                source=source_type
            )
            db.session.add(sailor)
            existing_dict[name_normalized] = sailor
            sailors_added += 1

        if season_code:
            note_roster_sighting(sailor, source_type, season_code)

        # Commit in batches and give Neon a rest
        if (idx + 1) % batch_size == 0:
            db.session.commit()
            logger.info(f"Progress: {idx + 1}/{total_rows} ({(idx+1)/total_rows*100:.1f}%) - Added {sailors_added}, Updated {sailors_updated}")
            time.sleep(0.5)  # Give Neon 500ms rest between batches

    # Final commit
    db.session.commit()
    logger.info(f"✓ Stored {sailors_added} new sailors, updated {sailors_updated} existing sailors")


def store_results_in_db(results_df: pd.DataFrame, source_type: str):
    """Store results from DataFrame into database - optimized with batching"""
    results_added = 0
    results_updated = 0
    # Commit every 50 rows with a short pause. This was 10 rows and 0.5s,
    # which on a full season (83,000 rows) spent 70 minutes asleep and
    # pushed the weekly job past its time limit.
    batch_size = 50
    commit_pause = 0.2
    total_rows = len(results_df)

    logger.info(f"Processing {total_rows} result records...")

    # Pre-load the sailors once each (a sailor has many result rows)
    all_sailor_names = sorted({str(name).lower().strip() for name in results_df['Sailor_Name']})

    # Small IN-lists keep each query short on Neon
    all_sailors = []
    query_batch_size = 50
    for i in range(0, len(all_sailor_names), query_batch_size):
        batch = all_sailor_names[i:i + query_batch_size]

        # Retry logic for transient connection issues
        max_retries = 3
        for attempt in range(max_retries):
            try:
                batch_results = SailorName.query.filter(
                    SailorName.name_normalized.in_(batch)
                ).all()
                all_sailors.extend(batch_results)
                break
            except Exception as e:
                if attempt < max_retries - 1:
                    logger.warning(f"Query batch {i//query_batch_size + 1} failed (attempt {attempt + 1}/{max_retries}), retrying...")
                    db.session.rollback()
                    time.sleep(1)  # Wait before retry
                    continue
                else:
                    logger.error(f"Query batch {i//query_batch_size + 1} failed after {max_retries} attempts")
                    raise

        if (i + query_batch_size) % 1000 == 0:  # Progress every 1000
            logger.info(f"Pre-loaded {min(i + query_batch_size, len(all_sailor_names))}/{len(all_sailor_names)} sailors...")

    sailor_lookup = {s.name_normalized: s for s in all_sailors}
    logger.info(f"✓ Pre-loaded {len(sailor_lookup)} sailors")

    # Pre-load existing results to avoid repeated queries
    sailor_ids = [s.id for s in all_sailors]
    if source_type == 'hs':
        existing_results = HSResult.query.filter(HSResult.sailor_name_id.in_(sailor_ids)).all()
        existing_lookup = {(r.sailor_name_id, r.regatta_name): r for r in existing_results}
    else:
        existing_results = CollegeResult.query.filter(CollegeResult.sailor_name_id.in_(sailor_ids)).all()
        existing_lookup = {(r.sailor_name_id, r.regatta_name): r for r in existing_results}
    logger.info(f"✓ Pre-loaded {len(existing_lookup)} existing results")

    for idx, row in results_df.iterrows():
        sailor_name = row['Sailor_Name']
        name_normalized = sailor_name.lower().strip()

        # Find sailor in pre-loaded lookup
        sailor = sailor_lookup.get(name_normalized)
        if not sailor:
            logger.warning(f"Sailor not found: {sailor_name}")
            continue

        # Parse place and total from "21/32" format
        if pd.notna(row.get('Place')) and pd.notna(row.get('Total')):
            place_numeric = int(row['Place'])
            total_boats = int(row['Total'])
            place_str = f"{place_numeric}/{total_boats}"
        else:
            continue

        # Parse date (multiple site formats; warns on strings it can't read).
        # The season code from the regatta link carries the year, which the
        # date cell on the sailor pages leaves out.
        season_code = row.get('Regatta_Season') if pd.notna(row.get('Regatta_Season')) else None
        regatta_date = _parse_regatta_date(row.get('Date'), season_code)

        regatta_link = row.get('Regatta_Link') if pd.notna(row.get('Regatta_Link')) else None
        position = row.get('Position') if pd.notna(row.get('Position')) else None
        division = row.get('Division') if pd.notna(row.get('Division')) else None

        # Build raw row data
        raw_row = (f"{row['Regatta']} | {row['Result']} | {position or ''} | "
                   f"{row.get('Source', '')} | {row.get('Date', '')}")

        # Create result record
        result_data = {
            'sailor_name_id': sailor.id,
            'regatta_name': row['Regatta'],
            'regatta_link': regatta_link,
            'regatta_date': regatta_date,
            'place': place_str,
            'place_numeric': place_numeric,
            'total_boats': total_boats,
            'position': position,
            'division': division,
            'school': sailor.school,
            'raw_row_data': raw_row
        }

        # Store in appropriate table (check pre-loaded existing results)
        result_key = (sailor.id, row['Regatta'])

        matches_source = (source_type == 'hs' and row.get('Source') == 'HS') or \
                         (source_type == 'college' and row.get('Source') == 'College')

        if matches_source:
            if result_key in existing_lookup:
                # Backfill date/position/division on rows stored before the
                # scraper captured them
                existing = existing_lookup[result_key]
                updated = False
                if existing.regatta_date is None and regatta_date:
                    existing.regatta_date = regatta_date
                    updated = True
                if existing.regatta_link is None and regatta_link:
                    existing.regatta_link = regatta_link
                    updated = True
                if existing.position is None and position:
                    existing.position = position
                    updated = True
                if existing.division is None and division:
                    existing.division = division
                    updated = True
                if updated:
                    results_updated += 1
            else:
                model_cls = HSResult if source_type == 'hs' else CollegeResult
                result = model_cls(**result_data)
                db.session.add(result)
                existing_lookup[result_key] = result  # Add to lookup to prevent duplicates in same batch
                results_added += 1

        # Commit in batches and give Neon a rest
        if (idx + 1) % batch_size == 0:
            db.session.commit()
            if (idx + 1) % (batch_size * 10) == 0:
                logger.info(f"Progress: {idx + 1}/{total_rows} ({(idx+1)/total_rows*100:.1f}%) - Added {results_added} results")
            time.sleep(commit_pause)  # a short rest for Neon between commits

    # Final commit
    db.session.commit()
    logger.info(f"✓ Stored {results_added} new results, backfilled {results_updated} existing results")
    return results_added, results_updated


def run_full_hs_scraper(limit_schools=None, limit_sailors=None):
    """
    Full HS scraper using user's proven 3-step approach

    Args:
        limit_schools: Max schools to scrape (None = all)
        limit_sailors: Max sailors to scrape results for (None = all)
    """
    from app import app

    with app.app_context():
        logger.info("="*70)
        logger.info("  STEP 1: Scraping HS Schools")
        logger.info("="*70)

        # Use user's school_scraper
        schools_df = school_scraper.scrape_schools(source_type='hs')

        if schools_df.empty:
            logger.error("No schools found")
            return

        schools_df = school_scraper.verify_url_slugs(schools_df)

        if limit_schools:
            schools_df = schools_df.head(limit_schools)
            logger.info(f"Limited to {limit_schools} schools")

        # Store schools in database
        store_schools_in_db(schools_df, 'hs')

        logger.info("="*70)
        logger.info("  STEP 2: Scraping HS Rosters")
        logger.info("="*70)

        # Use user's roster_scraper
        seasons = ["f26", "s26", "f25", "s25", "f24", "s24", "f23", "s23", "f22", "s22"]
        rosters_df = roster_scraper.scrape_all_rosters(schools_df, seasons, source_type='hs')

        if rosters_df.empty:
            logger.error("No rosters found")
            return

        # Store sailors in database
        store_sailors_in_db(rosters_df, 'hs')

        logger.info("="*70)
        logger.info("  STEP 3: Scraping Individual Sailor Results")
        logger.info("="*70)

        # Limit sailors if requested
        if limit_sailors:
            rosters_df = rosters_df.head(limit_sailors)
            logger.info(f"Limited to {limit_sailors} sailors")

        # Use user's scraper_v2
        results_df = scraper_v2.scrape_batch_sailors(rosters_df, delay=0.5, save_interval=50)

        if not results_df.empty:
            # Store results in database
            store_results_in_db(results_df, 'hs')

        logger.info("="*70)
        logger.info("  HS SCRAPING COMPLETE")
        logger.info("="*70)


def run_full_college_scraper(limit_schools=None, limit_sailors=None):
    """
    Full College scraper using user's proven 3-step approach

    Args:
        limit_schools: Max schools to scrape (None = all)
        limit_sailors: Max sailors to scrape results for (None = all)
    """
    from app import app

    with app.app_context():
        logger.info("="*70)
        logger.info("  STEP 1: Scraping COLLEGE Schools")
        logger.info("="*70)

        # Use user's school_scraper with college source
        schools_df = school_scraper.scrape_schools(source_type='college')

        if schools_df.empty:
            logger.error("No schools found")
            return

        schools_df = school_scraper.verify_url_slugs(schools_df)

        if limit_schools:
            schools_df = schools_df.head(limit_schools)
            logger.info(f"Limited to {limit_schools} schools")

        # Store schools in database
        store_schools_in_db(schools_df, 'college')

        logger.info("="*70)
        logger.info("  STEP 2: Scraping COLLEGE Rosters")
        logger.info("="*70)

        # Use user's roster_scraper with college source
        seasons = ["f26", "s26", "f25", "s25", "f24", "s24", "f23", "s23", "f22", "s22"]
        rosters_df = roster_scraper.scrape_all_rosters(schools_df, seasons, source_type='college')

        if rosters_df.empty:
            logger.error("No rosters found")
            return

        # Store sailors in database
        store_sailors_in_db(rosters_df, 'college')

        logger.info("="*70)
        logger.info("  STEP 3: Scraping Individual Sailor Results")
        logger.info("="*70)

        if limit_sailors:
            rosters_df = rosters_df.head(limit_sailors)
            logger.info(f"Limited to {limit_sailors} sailors")

        results_df = scraper_v2.scrape_batch_sailors(rosters_df, delay=0.5, save_interval=50)

        if not results_df.empty:
            store_results_in_db(results_df, 'college')

        logger.info("="*70)
        logger.info("  COLLEGE SCRAPING COMPLETE")
        logger.info("="*70)


# ============================================================================
# SEASON-SPECIFIC SCRAPING FUNCTIONS
# ============================================================================

def scrape_schools_only(source_type='hs'):
    """
    Step 1: Scrape all schools and store in database
    Note: Schools don't change by season, so this scrapes all schools

    Returns:
        Number of schools stored
    """
    from app import app

    with app.app_context():
        _attach_db_log_handler()
        logger.info("="*70)
        logger.info(f"  STEP 1: Scraping {source_type.upper()} Schools")
        logger.info("="*70)

        # Use user's school_scraper with source_type parameter
        schools_df = school_scraper.scrape_schools(source_type=source_type)

        if schools_df.empty:
            logger.error("No schools found")
            return 0

        schools_df = school_scraper.verify_url_slugs(schools_df)
        _db_log(f"Step 1 ({source_type.upper()}): school list scrape finished — {len(schools_df)} schools",
                step='schools', section='scrape', source=source_type)

        # Store schools in database
        store_schools_in_db(schools_df, source_type)
        _db_log(f"Step 1 ({source_type.upper()}): school store finished — {len(schools_df)} schools",
                step='schools', section='store', source=source_type)

        logger.info(f"✓ Stored {len(schools_df)} schools")
        return len(schools_df)


def scrape_rosters_for_season(season_code: str, source_type='hs'):
    """
    Step 2: Scrape rosters for a specific season using schools from database

    Args:
        season_code: Season to scrape (e.g., "f25", "s24")
        source_type: 'hs' or 'college'

    Returns:
        Number of sailors stored
    """
    from app import app

    with app.app_context():
        _attach_db_log_handler()
        logger.info("="*70)
        logger.info(f"  STEP 2: Scraping {source_type.upper()} Rosters for {season_code.upper()}")
        logger.info("="*70)

        # Get schools from database
        schools = School.query.filter_by(source=source_type).all()

        if not schools:
            logger.error(f"No schools found in database for {source_type}. Run Step 1 first.")
            return 0

        logger.info(f"Found {len(schools)} schools in database")

        # Convert to DataFrame format expected by roster_scraper
        schools_data = []
        for school in schools:
            schools_data.append({
                'School_Name': school.name,
                'URL_Slug': school.url_slug,
                'District': school.district or '',
                'Full_URL': school.full_url or ''
            })

        schools_df = pd.DataFrame(schools_data)

        # Use user's roster_scraper for single season
        rosters_df = roster_scraper.scrape_all_rosters(schools_df, seasons=[season_code], source_type=source_type)

        if rosters_df.empty:
            logger.warning(f"No rosters found for season {season_code}")
            return 0

        _db_log(f"Step 2 ({source_type.upper()} {season_code.upper()}): roster scrape finished — {len(rosters_df)} sailor rows",
                step='rosters', section='scrape', season=season_code, source=source_type)

        # Store sailors in database, recording that each is on this season's roster
        store_sailors_in_db(rosters_df, source_type, season_code=season_code)
        _db_log(f"Step 2 ({source_type.upper()} {season_code.upper()}): sailor store finished — {len(rosters_df)} sailor rows",
                step='rosters', section='store', season=season_code, source=source_type)

        logger.info(f"✓ Stored {len(rosters_df)} sailor records for {season_code}")
        return len(rosters_df)


def results_batch_size():
    """Sailors scraped between saves in step 3 (env SCHOOL_RESULTS_BATCH_SIZE)"""
    return max(1, int(os.environ.get('SCHOOL_RESULTS_BATCH_SIZE', '250')))


def frozen_refresh_per_run():
    """
    Frozen sailors re-read on each run, oldest read first (env
    SCHOOL_FROZEN_REFRESH_PER_RUN, 0 = never). A slow rotation through the
    finished sailors: it picks up late corrections to old regattas and
    bounds how long a wrongly frozen sailor can stay unnoticed.
    """
    return max(0, int(os.environ.get('SCHOOL_FROZEN_REFRESH_PER_RUN', '250')))


# ---------------------------------------------------------------------------
# Which sailors the results step scrapes
#
# A sailor's page lists their whole history, so re-reading it only pays off
# while they are still racing. For each site (hs, college) every sailor is
# in exactly one group:
#
#   active   on the newest roster this site has in the database (the
#            "frontier" season). Scraped on every run.
#   pending  not on that roster, and not yet read since leaving it. Scraped
#            once more -- the last regattas of their final season may have
#            been posted after their last weekly read -- and then frozen.
#   frozen   read after leaving the roster. Skipped, except for a small
#            oldest-first refresh each run.
#
# A frozen sailor who shows up on a newer roster is unfrozen by the roster
# step (note_roster_sighting) and is active again in the same run.
#
# Safety rules, in order of importance:
#   - A sailor is frozen only after their page was actually read: HTTP 200,
#     or 404 (no page on this site). A failed request changes nothing, so
#     they are tried again next run.
#   - State is written only after that batch's results are stored.
#   - With no roster information at all (frontier unknown) nobody can be
#     told apart, so everyone is scraped and nobody is frozen.
# ---------------------------------------------------------------------------

GROUP_ACTIVE = 'active'
GROUP_PENDING = 'pending'
GROUP_REFRESH = 'refresh'
GROUP_UNKNOWN = 'unknown'   # no roster information: scrape, never freeze


def roster_frontier(source_type):
    """The newest season any sailor has been seen on this site's rosters, or None"""
    column = getattr(SailorName, f'{source_type}_roster_season')
    codes = [code for (code,) in db.session.query(column).filter(column.isnot(None)).distinct()]
    codes = [code for code in codes if season_key(code) is not None]
    return max(codes, key=season_key) if codes else None


def plan_results_scrape(source_type, all_sailors=False, refresh_limit=None):
    """
    Decide who the results step reads for `source_type`.

    Returns a dict:
        frontier   the roster season that defines "active" (None = unknown)
        sailors    [(id, name, school, group), ...] in scrape order: active
                   first, then pending, then the frozen refresh; within a
                   group the least recently read come first, so a run that
                   is cut short does not starve the same sailors every week
        counts     {'total', 'active', 'pending', 'refresh', 'frozen_skipped'}

    all_sailors=True reads every frozen sailor as well (a manual full
    refresh); the grouping, and therefore what gets frozen, is unchanged.
    """
    if refresh_limit is None:
        refresh_limit = frozen_refresh_per_run()
    roster_col = f'{source_type}_roster_season'
    scraped_col = f'{source_type}_results_scraped_at'
    frozen_col = f'{source_type}_results_frozen'

    rows = db.session.query(
        SailorName.id, SailorName.name, SailorName.school,
        getattr(SailorName, roster_col), getattr(SailorName, scraped_col),
        getattr(SailorName, frozen_col),
    ).filter(SailorName.source.in_([source_type, 'both'])).all()

    frontier = roster_frontier(source_type)

    def oldest_first(row):
        # never read sorts before any date; id keeps the order stable
        return (row[4] is not None, row[4] or datetime.min, row[0])

    groups = {GROUP_ACTIVE: [], GROUP_PENDING: [], GROUP_REFRESH: [], GROUP_UNKNOWN: []}
    frozen = []
    frontier_key = season_key(frontier)
    for row in rows:
        if frontier is None:
            groups[GROUP_UNKNOWN].append(row)
        elif season_key(row[3]) == frontier_key:
            groups[GROUP_ACTIVE].append(row)
        elif row[5]:
            frozen.append(row)
        else:
            groups[GROUP_PENDING].append(row)

    frozen.sort(key=oldest_first)
    groups[GROUP_REFRESH] = frozen if all_sailors else frozen[:refresh_limit]

    ordered = []
    for group in (GROUP_UNKNOWN, GROUP_ACTIVE, GROUP_PENDING, GROUP_REFRESH):
        members = groups[group] if group == GROUP_REFRESH else sorted(groups[group], key=oldest_first)
        ordered.extend((row[0], row[1], row[2] or '', group) for row in members)

    return {
        'frontier': frontier,
        'sailors': ordered,
        'counts': {
            'total': len(rows),
            'active': len(groups[GROUP_ACTIVE]) + len(groups[GROUP_UNKNOWN]),
            'pending': len(groups[GROUP_PENDING]),
            'refresh': len(groups[GROUP_REFRESH]),
            'frozen_skipped': len(frozen) - len(groups[GROUP_REFRESH]),
        },
    }


def record_results_scraped(source_type, read_ids, freeze_ids, when=None):
    """
    Mark sailors whose page was read: all of `read_ids` get the read time,
    and `freeze_ids` (a subset: those not on the current roster) are frozen.
    One UPDATE per set, committed here.
    """
    when = when or datetime.utcnow()
    scraped_col = f'{source_type}_results_scraped_at'
    frozen_col = f'{source_type}_results_frozen'
    freeze_ids = set(freeze_ids)
    keep_ids = [i for i in read_ids if i not in freeze_ids]

    for ids, values in ((keep_ids, {scraped_col: when}),
                        (sorted(freeze_ids), {scraped_col: when, frozen_col: True})):
        for start in range(0, len(ids), 500):
            SailorName.query.filter(SailorName.id.in_(ids[start:start + 500])).update(
                values, synchronize_session=False)
    db.session.commit()


def scrape_results_for_season(season_code: str, source_type='hs', all_sailors=False):
    """
    Step 3: read sailor pages on one site and store their results.

    Reads the sailors plan_results_scrape selects -- those on the current
    roster, those who have left it and still need one final read, and a
    small refresh of finished ones -- in batches, storing each batch before
    the next begins.

    Args:
        season_code: the season this run is for (e.g. "f26"); used for the
            log lines. Who is "active" comes from the rosters in the
            database, not from this argument.
        source_type: 'hs' or 'college'
        all_sailors: also read every frozen sailor (manual full refresh)

    Returns:
        Number of result rows read
    """
    from app import app

    with app.app_context():
        _attach_db_log_handler()
        logger.info("="*70)
        logger.info(f"  STEP 3: Scraping {source_type.upper()} Results for {season_code.upper()}")
        logger.info("="*70)

        plan = plan_results_scrape(source_type, all_sailors=all_sailors)
        counts, frontier, sailors = plan['counts'], plan['frontier'], plan['sailors']

        if not counts['total']:
            logger.error(f"No sailors found in database for {source_type}. Run Step 2 first.")
            return 0

        label = f"Step 3 ({source_type.upper()} {season_code.upper()})"
        if frontier is None:
            logger.warning(f"{label}: no roster season is recorded for {source_type} yet, so every "
                           f"sailor ({counts['total']}) is scraped and none is frozen. "
                           f"Run Step 2 (rosters) first to enable skipping.")
        else:
            logger.info(f"{label}: {counts['total']} sailors in database; current roster is "
                        f"{frontier.upper()}. Scraping {len(sailors)}: {counts['active']} on the roster, "
                        f"{counts['pending']} final read after leaving it, {counts['refresh']} "
                        f"refresh of finished sailors. Skipping {counts['frozen_skipped']} finished.")
        if not sailors:
            logger.info(f"{label}: nothing to scrape")
            return 0

        # Scrape and store in batches of sailors. Storing only once at the
        # very end meant a run cut off by the job's time limit kept nothing:
        # the college scrape reached sailor 4,674 of 5,612 four weeks running
        # and saved none of it. Now an interrupted run loses at most the
        # batch it was in.
        batch_size = results_batch_size()
        total = len(sailors)
        batches = (total + batch_size - 1) // batch_size
        rows_seen = rows_added = failed_batches = 0
        pages = {scraper_v2.PAGE_OK: 0, scraper_v2.PAGE_MISSING: 0, scraper_v2.PAGE_ERROR: 0}
        error_details = {}
        newly_frozen = 0

        for number, start in enumerate(range(0, total, batch_size), 1):
            end = min(start + batch_size, total)
            batch = sailors[start:end]
            chunk = pd.DataFrame([{'Sailor_Name': name, 'School': school}
                                  for _, name, school, _ in batch])
            logger.info(f"{label}: batch {number}/{batches}, sailors {start + 1}-{end} of {total}")
            try:
                results_df, outcomes = scraper_v2.scrape_batch_sailors_for_source(
                    chunk, source_type, delay=0.5, offset=start, total=total)
                if len(outcomes) != len(batch):
                    raise RuntimeError(f"scraper returned {len(outcomes)} outcomes for {len(batch)} sailors")
                added = 0
                if not results_df.empty:
                    added, _ = store_results_in_db(results_df, source_type)

                # Only now, with the batch's results stored, record who was read
                read_ids, freeze_ids = [], []
                batch_pages = dict.fromkeys(pages, 0)
                batch_errors = {}
                batch_frozen = 0
                for (sailor_id, _, _, group), (_, status, detail) in zip(batch, outcomes):
                    batch_pages[status] += 1
                    if status == scraper_v2.PAGE_ERROR:
                        # unknown outcome: leave the sailor exactly as they were
                        batch_errors[detail] = batch_errors.get(detail, 0) + 1
                        continue
                    read_ids.append(sailor_id)
                    if frontier is not None and group in (GROUP_PENDING, GROUP_REFRESH):
                        freeze_ids.append(sailor_id)
                        batch_frozen += group == GROUP_PENDING
                record_results_scraped(source_type, read_ids, freeze_ids)
            except Exception as e:  # one bad batch must not cost the batches after it
                db.session.rollback()
                failed_batches += 1
                logger.exception(f"{label}: batch {number}/{batches} failed: {e}")
                continue
            # Totals count only batches that were stored and recorded
            for status, n in batch_pages.items():
                pages[status] += n
            for detail, n in batch_errors.items():
                error_details[detail] = error_details.get(detail, 0) + n
            newly_frozen += batch_frozen
            rows_seen += len(results_df)
            rows_added += added
            logger.info(f"{label}: saved through sailor {end} of {total} — "
                        f"{rows_seen} result rows read, {rows_added} new so far")

        attempted = sum(pages.values())
        errors = pages[scraper_v2.PAGE_ERROR]
        # More than half the requests failing is the site being unreachable,
        # not a few flaky pages: report it as a failed step
        outage = attempted >= 20 and errors * 2 > attempted
        top_errors = ', '.join(f"{detail} x{n}" for detail, n in
                               sorted(error_details.items(), key=lambda kv: -kv[1])[:3])

        _db_log(f"{label}: results finished — {attempted} of {counts['total']} sailors read "
                f"({counts['active']} on roster {(frontier or 'unknown').upper()}, "
                f"{counts['pending']} final reads, {counts['refresh']} refresh; "
                f"{counts['frozen_skipped']} finished sailors skipped); "
                f"{rows_seen} result rows read, {rows_added} new; "
                f"pages: {pages[scraper_v2.PAGE_OK]} read, {pages[scraper_v2.PAGE_MISSING]} no page, "
                f"{errors} failed" + (f" ({top_errors})" if top_errors else '')
                + f"; {newly_frozen} newly finished"
                + (f"; {failed_batches} of {batches} batches failed" if failed_batches else ''),
                level='ERROR' if failed_batches or outage else 'INFO',
                step='results', section='store', season=season_code, source=source_type)

        if failed_batches:
            raise RuntimeError(f"{failed_batches} of {batches} result batches failed "
                               f"({rows_added} new results were still saved)")
        if outage:
            raise RuntimeError(f"{errors} of {attempted} sailor pages could not be fetched "
                               f"({top_errors}); those sailors are retried next run")
        if not rows_seen:
            logger.warning(f"No results found for season {season_code}")
            return 0

        logger.info(f"✓ Stored {rows_added} new results ({rows_seen} read) for {season_code}")
        return rows_seen


SEASON_STEPS = ('schools', 'rosters', 'results')
SOURCES = ('hs', 'college')


def current_season(today=None):
    """
    The TechScore season code for a date: 'f26' from August through
    December, 's26' from January through July. August belongs to the fall
    season so a scheduled run in late summer sees the new rosters as soon
    as they appear.
    """
    today = today or date.today()
    letter = 'f' if today.month >= 8 else 's'
    return f"{letter}{today.year % 100:02d}"


def run_season_scrape(source='both', season=None, step='all', log=None, all_sailors=False):
    """
    The three-step season scrape as one call, for the GitHub Actions job
    (`flask scrape-schools`). Each step runs for each source in turn and a
    failing source does not stop the others. Returns a dict of
    {(step, source): count or 'error: ...'}.

    Steps are the same functions the admin buttons used to start in a
    thread: schools (the school list, season-independent), rosters (the
    sailors on each school's roster for the season), results (the pages
    of the sailors who still need reading -- see plan_results_scrape;
    all_sailors=True also re-reads the finished ones).
    """
    log = log or logger.info
    season = (season or current_season()).lower()
    if not _SEASON_CODE_RE.match(season):
        raise ValueError(f"Season must look like f26 or s26, not {season!r}")
    sources = SOURCES if source == 'both' else (source,)
    if any(s not in SOURCES for s in sources):
        raise ValueError(f"Source must be hs, college or both, not {source!r}")
    steps = SEASON_STEPS if step == 'all' else (step,)
    if any(s not in SEASON_STEPS for s in steps):
        raise ValueError(f"Step must be one of {', '.join(SEASON_STEPS)} or all, not {step!r}")

    runners = {
        'schools': lambda src: scrape_schools_only(source_type=src),
        'rosters': lambda src: scrape_rosters_for_season(season_code=season, source_type=src),
        'results': lambda src: scrape_results_for_season(season_code=season, source_type=src,
                                                         all_sailors=all_sailors),
    }
    outcome = {}
    for step_name in steps:
        for src in sources:
            log(f"--- {step_name} / {src.upper()} / {season.upper()} ---")
            try:
                outcome[(step_name, src)] = runners[step_name](src)
            except Exception as e:  # keep going: the other source/steps are independent
                logger.exception(f"{step_name} failed for {src}: {e}")
                outcome[(step_name, src)] = f"error: {e}"
    return outcome


if __name__ == '__main__':
    # Test with limited scope
    run_full_hs_scraper(limit_schools=2, limit_sailors=10)
