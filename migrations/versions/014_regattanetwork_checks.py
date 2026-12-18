"""Add the Regatta Network event check table

Revision ID: 014_regattanetwork_checks
Revises: 013_repair_results_columns
Create Date: 2026-12-18

Regatta Network events are numbered sequentially. The scraper records each
event it finds here so later runs skip finals that already have results and
re-check only recent events whose results may still change. Results
themselves go into the existing regattas / results tables.

The table is created only when absent: a database built with
`flask init-db` (db.create_all) already has it.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '014_regattanetwork_checks'
down_revision = '013_repair_results_columns'
branch_labels = None
depends_on = None


def upgrade():
    if 'regattanetwork_checks' in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table('regattanetwork_checks',
        sa.Column('event_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('name', sa.String(length=300), nullable=True),
        sa.Column('start_date', sa.Date(), nullable=True),
        sa.Column('end_date', sa.Date(), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=True),
        sa.Column('result_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('check_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('last_checked_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('event_id')
    )
    op.create_index('ix_regattanetwork_checks_start_date', 'regattanetwork_checks', ['start_date'])
    op.create_index('ix_regattanetwork_checks_last_checked_at', 'regattanetwork_checks',
                    ['last_checked_at'])


def downgrade():
    op.drop_index('ix_regattanetwork_checks_last_checked_at', table_name='regattanetwork_checks')
    op.drop_index('ix_regattanetwork_checks_start_date', table_name='regattanetwork_checks')
    op.drop_table('regattanetwork_checks')
