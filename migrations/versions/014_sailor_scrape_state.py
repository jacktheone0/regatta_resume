"""Per-site scrape state on sailor_names

Revision ID: 014_sailor_scrape_state
Revises: 013_repair_results_columns
Create Date: 2026-12-03

The weekly HS/College results scrape re-read the page of every sailor ever
stored: 83,485 result rows read for 104 new ones. These columns let it tell
who is on the current roster (scrape weekly), who has left it and still
needs one final read, and who is finished (skip):

    <site>_roster_season       newest season seen on that site's rosters
    <site>_results_scraped_at  last successful read of that site's page
    <site>_results_frozen      read after leaving the roster; skip from now on

for <site> in hs, college. Existing rows start with no roster season and
not frozen, so the first run after this migration reads everyone once and
freezes those not on the current roster.

MERGING NOTE: this revises 013_repair_results_columns, the head of main on
2026-12-03. If main has gained another migration by the time this branch is
merged, re-point down_revision at main's head (`flask db heads` must print
exactly one) -- see "If the database and the code disagree about the
schema" in .github/SCRAPER_SETUP.md.

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '014_sailor_scrape_state'
down_revision = '013_repair_results_columns'
branch_labels = None
depends_on = None

SITES = ('hs', 'college')


def false_default():
    """
    Server default for a NOT NULL boolean, per dialect (same reason as in
    008_add_user_identity: a quoted 'false' is a truthy TEXT on SQLite).
    """
    return sa.text('false' if op.get_bind().dialect.name == 'postgresql' else '0')


def upgrade():
    # Batch mode: plain ALTER on Postgres, copy-and-move on SQLite
    with op.batch_alter_table('sailor_names') as batch:
        for site in SITES:
            batch.add_column(sa.Column(f'{site}_roster_season', sa.String(length=10), nullable=True))
            batch.add_column(sa.Column(f'{site}_results_scraped_at', sa.DateTime(), nullable=True))
            batch.add_column(sa.Column(f'{site}_results_frozen', sa.Boolean(), nullable=False,
                                       server_default=false_default()))


def downgrade():
    with op.batch_alter_table('sailor_names') as batch:
        for site in reversed(SITES):
            batch.drop_column(f'{site}_results_frozen')
            batch.drop_column(f'{site}_results_scraped_at')
            batch.drop_column(f'{site}_roster_season')
