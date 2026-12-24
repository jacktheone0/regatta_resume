"""
Utility functions for RegattaResume
"""
from models import (db, Result, Regatta, HSResult, CollegeResult, ManualResult,
                    SailorName)
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import Optional
import tempfile
import os

from sqlalchemy import func, desc

import stats


# ============================================================================
# RESUME ENTRIES
#
# A resume can mix four sources whose rows have incompatible shapes and whose
# primary keys collide (hs_results.id 5 and college_results.id 5 are different
# regattas). Everything downstream -- the builder, the shared page, the PDF --
# goes through the qualified key and the normalized ResumeEntry below, so there
# is exactly one place that knows the per-source quirks.
# ============================================================================

KIND_CLUBSPOT = 'clubspot'
KIND_HS = 'hs'
KIND_COLLEGE = 'college'
KIND_MANUAL = 'manual'

SOURCE_LABELS = {
    KIND_CLUBSPOT: 'ClubSpot',
    KIND_HS: 'High School',
    KIND_COLLEGE: 'College',
    KIND_MANUAL: 'Self-reported',
}


@dataclass
class ResumeEntry:
    """One regatta result, normalized across all four sources."""
    key: str
    kind: str
    regatta_name: str
    date: Optional[object] = None          # datetime.date
    place_numeric: Optional[int] = None
    total_boats: Optional[int] = None
    boat_or_division: Optional[str] = None
    role: Optional[str] = None
    team: Optional[str] = None
    location: Optional[str] = None
    link: Optional[str] = None
    notes: Optional[str] = None
    is_self_reported: bool = False
    is_verified: bool = True
    scoring_code: Optional[str] = None     # 'DNF', 'DNS'... when there is no place
    in_progress: bool = False              # regatta still running; place is provisional

    @property
    def source_label(self):
        return SOURCE_LABELS.get(self.kind, self.kind)

    @property
    def place_display(self):
        """
        "3/42" when the fleet size is known, else "3"; the scoring code
        (DNF, DSQ...) when the boat has no place.

        ClubSpot rows carry the fleet size since the results-quality change
        (older rows may not until re-parsed); HS/college rows always carry
        both halves.
        """
        if self.scoring_code:
            return self.scoring_code
        if self.place_numeric is None:
            return '--'
        if self.total_boats:
            return f'{self.place_numeric}/{self.total_boats}'
        return str(self.place_numeric)

    @property
    def place_ordinal(self):
        """"2nd" for the finish column; the fleet size is printed beside it."""
        if self.scoring_code:
            return self.scoring_code
        if self.place_numeric is None:
            return '--'
        return format_placement(self.place_numeric)

    @property
    def year(self):
        return self.date.year if self.date else None

    @property
    def is_podium(self):
        return self.place_numeric is not None and self.place_numeric <= 3


def make_result_key(kind, obj_id):
    """Qualified key for a result row, e.g. "hs:8841"."""
    return f'{kind}:{obj_id}'


def parse_result_key(raw):
    """
    Parse a qualified key into (kind, id).

    A bare int is a legacy ClubSpot `Result.id` from before the keys were
    qualified; migration 010 rewrites stored rows, but accept them anyway so an
    un-migrated row or an old client never silently drops results.
    """
    if raw is None:
        return None
    if isinstance(raw, int):
        return (KIND_CLUBSPOT, raw)

    text = str(raw)
    if ':' not in text:
        return (KIND_CLUBSPOT, int(text)) if text.isdigit() else None

    kind, _, id_part = text.partition(':')
    if kind not in SOURCE_LABELS or not id_part.isdigit():
        return None
    return (kind, int(id_part))


def _entry_from_clubspot(result, regatta):
    return ResumeEntry(
        key=make_result_key(KIND_CLUBSPOT, result.id),
        kind=KIND_CLUBSPOT,
        regatta_name=regatta.name,
        date=regatta.start_date,
        place_numeric=result.placement,
        total_boats=result.fleet_size,
        boat_or_division=result.boat_type or result.division,
        role=result.role,
        team=result.team_name,
        location=regatta.location,
        link=regatta.source_url,
        scoring_code=result.scoring_code,
        in_progress=(regatta.status == 'in_progress'),
    )


def _entry_from_scored(row, kind):
    """HSResult / CollegeResult share a shape."""
    return ResumeEntry(
        key=make_result_key(kind, row.id),
        kind=kind,
        regatta_name=row.regatta_name,
        date=row.regatta_date,
        place_numeric=row.place_numeric,
        total_boats=row.total_boats,
        boat_or_division=row.division,
        role=row.position,
        team=row.school,
        link=row.regatta_link,
    )


def _entry_from_manual(row):
    return ResumeEntry(
        key=make_result_key(KIND_MANUAL, row.id),
        kind=KIND_MANUAL,
        regatta_name=row.regatta_name,
        date=row.regatta_date,
        place_numeric=row.place_numeric,
        total_boats=row.total_boats,
        boat_or_division=row.boat_type or row.division,
        role=row.role,
        team=row.team_name,
        location=row.location,
        link=row.source_url,
        notes=row.notes,
        is_self_reported=True,
        is_verified=bool(row.verified),
    )


def _sort_entries(entries):
    """Newest first; undated entries last rather than crashing the sort."""
    return sorted(
        entries,
        key=lambda e: (e.date is not None, e.date or datetime.min.date()),
        reverse=True
    )


def collect_user_entries(user):
    """
    Every result available to this user, grouped by kind, for the builder.

    Pulls across all claimed profiles -- a sailor usually holds a ClubSpot
    profile and one or more HS/college names, and the point of the resume is to
    put them on one page.
    """
    grouped = {k: [] for k in (KIND_CLUBSPOT, KIND_HS, KIND_COLLEGE, KIND_MANUAL)}
    if user is None or not user.is_authenticated:
        return grouped

    sailor_ids = [s.id for s in user.claimed_sailors]
    name_ids = [n.id for n in user.claimed_names]

    if sailor_ids:
        rows = db.session.query(Result, Regatta).join(
            Regatta, Result.regatta_id == Regatta.id
        ).filter(Result.sailor_id.in_(sailor_ids)).all()
        grouped[KIND_CLUBSPOT] = [_entry_from_clubspot(r, g) for r, g in rows]

    if name_ids:
        grouped[KIND_HS] = [
            _entry_from_scored(r, KIND_HS) for r in
            HSResult.query.filter(HSResult.sailor_name_id.in_(name_ids)).all()
        ]
        grouped[KIND_COLLEGE] = [
            _entry_from_scored(r, KIND_COLLEGE) for r in
            CollegeResult.query.filter(CollegeResult.sailor_name_id.in_(name_ids)).all()
        ]

    grouped[KIND_MANUAL] = [
        _entry_from_manual(r) for r in
        ManualResult.query.filter_by(user_id=user.id).all()
    ]

    return {k: _sort_entries(v) for k, v in grouped.items()}


def resolve_resume_entries(resume_link):
    """
    The entries a resume should display, newest first.

    One grouped query per kind rather than one per selected row. Used by both
    the shared page and the PDF export, which previously duplicated this
    selection logic and could drift apart.
    """
    selected = resume_link.selected_result_ids

    if not selected:
        return _default_entries(resume_link)

    by_kind = {}
    for raw in selected:
        parsed = parse_result_key(raw)
        if parsed:
            by_kind.setdefault(parsed[0], []).append(parsed[1])

    # Scope scraped results to what the owner still holds an approved claim
    # on. The ids come from a selection stored when the link was made; a claim
    # released or revoked since then must take its results off the page.
    sailor_ids, name_ids = _owned_profile_ids(resume_link)

    entries = []

    if by_kind.get(KIND_CLUBSPOT) and sailor_ids:
        rows = db.session.query(Result, Regatta).join(
            Regatta, Result.regatta_id == Regatta.id
        ).filter(Result.id.in_(by_kind[KIND_CLUBSPOT]),
                 Result.sailor_id.in_(sailor_ids)).all()
        entries += [_entry_from_clubspot(r, g) for r, g in rows]

    if by_kind.get(KIND_HS) and name_ids:
        entries += [_entry_from_scored(r, KIND_HS) for r in
                    HSResult.query.filter(HSResult.id.in_(by_kind[KIND_HS]),
                                          HSResult.sailor_name_id.in_(name_ids)).all()]

    if by_kind.get(KIND_COLLEGE) and name_ids:
        entries += [_entry_from_scored(r, KIND_COLLEGE) for r in
                    CollegeResult.query.filter(
                        CollegeResult.id.in_(by_kind[KIND_COLLEGE]),
                        CollegeResult.sailor_name_id.in_(name_ids)).all()]

    if by_kind.get(KIND_MANUAL):
        # Scope manual results to the resume's owner: these ids come from a
        # stored selection, and a result the owner no longer owns must not
        # keep rendering on their page.
        query = ManualResult.query.filter(ManualResult.id.in_(by_kind[KIND_MANUAL]))
        if resume_link.user_id:
            query = query.filter(ManualResult.user_id == resume_link.user_id)
        entries += [_entry_from_manual(r) for r in query.all()]

    return _sort_entries(entries)


def _owned_profile_ids(resume_link):
    """
    (ClubSpot sailor ids, SailorName ids) whose results a resume may show.

    For an owned link that is the owner's approved claims, read fresh on every
    render. A legacy link with no owner keeps showing the one ClubSpot sailor
    it was created for.
    """
    if resume_link.user_id:
        owner = resume_link.user
        if owner is None:
            return [], []
        return ([s.id for s in owner.claimed_sailors],
                [n.id for n in owner.claimed_names])
    if resume_link.sailor_id:
        return [resume_link.sailor_id], []
    return [], []


def _default_entries(resume_link):
    """Everything the owner has, for a resume saved with no explicit selection."""
    if resume_link.user_id and resume_link.user:
        grouped = collect_user_entries(resume_link.user)
        return _sort_entries([e for group in grouped.values() for e in group])

    # Legacy link with no user_id: fall back to the ClubSpot sailor it was
    # created for.
    if resume_link.sailor_id:
        rows = db.session.query(Result, Regatta).join(
            Regatta, Result.regatta_id == Regatta.id
        ).filter(Result.sailor_id == resume_link.sailor_id).all()
        return _sort_entries([_entry_from_clubspot(r, g) for r, g in rows])

    return []


def resume_display_name(resume_link):
    """
    Name to print at the top of a resume.

    The account's chosen name wins over the scraped spelling: the scraped rows
    carry whatever the regatta organizers typed.
    """
    if resume_link.user:
        return resume_link.user.resume_name
    if resume_link.sailor:
        return resume_link.sailor.name
    return 'Sailing Resume'


def resume_subtitle(resume_link):
    """Club/school line under the name, if we have one."""
    user = resume_link.user
    if user and user.primary_school:
        return user.primary_school
    if resume_link.sailor and resume_link.sailor.home_club:
        return resume_link.sailor.home_club
    if user:
        for name in user.claimed_names:
            if name.school:
                return name.school
    return None


def stats_from_entries(entries):
    """
    Resume stats computed from the displayed entries.

    `calculate_stats` only knows ClubSpot `Result` rows, so it reports zeros for
    an HS/college sailor. This works off whatever is actually on the resume.
    """
    placements = [e.place_numeric for e in entries if e.place_numeric is not None]
    years = [e.year for e in entries if e.year]

    return {
        'total_regattas': len(entries),
        'best_finish': min(placements) if placements else None,
        'average_placement': round(sum(placements) / len(placements), 1) if placements else None,
        'top_3_count': len([p for p in placements if p <= 3]),
        'top_10_count': len([p for p in placements if p <= 10]),
        'years_active': (max(years) - min(years) + 1) if years else None,
        'first_year': min(years) if years else None,
        'last_year': max(years) if years else None,
        'self_reported_count': len([e for e in entries if e.is_self_reported]),
        'source_counts': {
            SOURCE_LABELS[k]: len([e for e in entries if e.kind == k])
            for k in (KIND_CLUBSPOT, KIND_HS, KIND_COLLEGE, KIND_MANUAL)
            if any(e.kind == k for e in entries)
        },
    }


# ============================================================================
# RESUME PRESENTATION
#
# Styles and sort orders are both stored on ResumeLink and both arrive from
# the client, so each is validated against these dicts before it reaches a
# template name or a sort key.
# ============================================================================

RESUME_STYLES = {
    'classic': 'Classic',
    'modern': 'Modern',
    'minimal': 'Minimal',
    'executive': 'Executive',
}
DEFAULT_RESUME_STYLE = 'modern'

RESUME_SORTS = {
    'date': 'Date',
    'best': 'Best result',
    'class': 'Class',
    'name': 'Name',
}
DEFAULT_RESUME_SORT = 'date'


def clean_resume_style(value):
    return value if value in RESUME_STYLES else DEFAULT_RESUME_STYLE


def clean_resume_sort(value):
    return value if value in RESUME_SORTS else DEFAULT_RESUME_SORT


def _newest_first_key(e):
    return (e.date is not None, e.date or datetime.min.date())


def group_resume_entries(entries, sort):
    """
    Order resume entries and split them into headed sections.

    Returns a list of (heading, entries) pairs; heading is None for the flat
    orders. Date groups by season so a long history reads like a CV; class
    groups by boat/division with the most-sailed class first.
    """
    sort = clean_resume_sort(sort)
    newest = sorted(entries, key=_newest_first_key, reverse=True)

    if sort == 'best':
        # Stable sorts: newest first within equal finishes, and among equal
        # places the bigger fleet ranks higher. Unplaced rows (DNF, no
        # result yet) go last.
        ranked = sorted(newest, key=lambda e: (
            e.place_numeric is None,
            e.place_numeric or 0,
            -(e.total_boats or 0),
        ))
        return [(None, ranked)]

    if sort == 'name':
        return [(None, sorted(newest, key=lambda e: (e.regatta_name or '').casefold()))]

    groups = {}
    for e in newest:
        if sort == 'class':
            label = (e.boat_or_division or '').strip() or 'Other'
        else:
            label = str(e.year) if e.year else 'Undated'
        groups.setdefault(label, []).append(e)

    if sort == 'class':
        order = sorted(groups, key=lambda k: (k == 'Other', -len(groups[k]), k.casefold()))
    else:
        # Already newest-first, so insertion order is season order
        order = list(groups)
    return [(label, groups[label]) for label in order]


def resume_context(resume_link, sort=None, style=None):
    """
    Template variables shared by the web page, the builder preview and the
    PDF, so the three cannot drift apart.

    `resume_link` only needs ResumeLink's attributes: the builder preview
    passes an unsaved stand-in rather than a model instance.
    """
    entries = resolve_resume_entries(resume_link)
    sort = clean_resume_sort(sort or getattr(resume_link, 'sort_order', None))
    stats = stats_from_entries(entries)
    return {
        'sailor': resume_link.sailor,
        'owner': resume_link.user,
        'display_name': resume_display_name(resume_link),
        'subtitle': resume_subtitle(resume_link),
        'resume_link': resume_link,
        'bio': resume_link.custom_bio or (resume_link.sailor.bio if resume_link.sailor else None),
        'entries': entries,
        'groups': group_resume_entries(entries, sort),
        'stats': stats,
        'best_finish': format_placement(stats['best_finish']) if stats['best_finish'] else None,
        'has_provisional': any(e.in_progress for e in entries),
        'sort': sort,
        'style': clean_resume_style(style or resume_link.template_style),
        'resume_sorts': RESUME_SORTS,
        'resume_styles': RESUME_STYLES,
    }


def calculate_stats(sailor):
    """
    Comprehensive statistics for a sailor: ClubSpot results plus HS/College
    results filed under the same normalized name, with places normalized to
    a 100-boat fleet (see stats.py). Keeps the keys templates always used.
    """
    return stats.summarize(stats.entries_for_sailor(sailor))


def get_performance_trends(sailor_id, months_back=6, boat_type=None):
    """
    Recent-vs-historical trend for coach view on standardized finish
    (place per 100 boats, lower is better), optionally for one boat class.
    """
    from models import Sailor
    sailor = db.session.get(Sailor, sailor_id)
    entries = stats.entries_for_sailor(sailor) if sailor else []
    return stats.trends(entries, months_back=months_back, boat_type=boat_type)


def calculate_consistency(placements):
    """
    Calculate consistency score from list of placements
    Lower score = more consistent

    Returns:
        float: Standard deviation of placements
    """
    if not placements or len(placements) < 2:
        return None

    mean = sum(placements) / len(placements)
    variance = sum((x - mean) ** 2 for x in placements) / len(placements)
    std_dev = variance ** 0.5

    return round(std_dev, 2)


def generate_pdf(resume_link, sort=None):
    """
    Generate PDF from resume link

    Args:
        resume_link: ResumeLink object
        sort: optional override of the link's saved sort order

    Returns:
        bytes: the PDF document
    """
    from flask import render_template, current_app
    from weasyprint import HTML

    # Same document partial as the web page; only the page chrome differs
    html_content = render_template('resume/pdf.html',
                                   **resume_context(resume_link, sort=sort))

    # Rendered in memory: the old NamedTemporaryFile(delete=False) left one
    # file in /tmp per download, forever.
    return HTML(string=html_content,
                base_url=current_app.config['BASE_URL']).write_pdf()


def format_placement(placement):
    """
    Format placement number with ordinal suffix

    Args:
        placement: int (e.g., 1, 2, 3, 21)

    Returns:
        str: Formatted placement (e.g., "1st", "2nd", "3rd", "11th", "21st", "111th")
    """
    if placement is None:
        return "N/A"

    # 11th, 12th, 13th (and 111th, 212th, ...) break the last-digit rule
    if placement % 100 in (11, 12, 13):
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(placement % 10, 'th')

    return f"{placement}{suffix}"


def get_recent_achievements(sailor_id, limit=5):
    """
    Get recent notable achievements for a sailor

    Returns:
        list of achievement dicts
    """
    achievements = []

    # Recent podium finishes
    recent_podiums = db.session.query(Result, Regatta).join(
        Regatta, Result.regatta_id == Regatta.id
    ).filter(
        Result.sailor_id == sailor_id,
        Result.placement <= 3
    ).order_by(desc(Regatta.start_date)).limit(limit).all()

    for result, regatta in recent_podiums:
        achievements.append({
            'type': 'podium',
            'text': f"{format_placement(result.placement)} at {regatta.name}",
            'date': regatta.start_date,
            'placement': result.placement
        })

    return achievements
