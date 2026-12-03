"""Repair: add the results-quality columns where 008 was skipped

Revision ID: 013_repair_results_columns
Revises: 012_resume_sort_order
Create Date: 2026-12-03

Two branches each added a migration after 007. The production database was
upgraded along the claim-profile chain (007 -> 008_add_user_identity -> ...
-> 011) before 008_results_crew_fleet_status reached main. When the two
were merged, 008_results_crew_fleet_status was placed *before*
008_add_user_identity in the chain; a database already at 011 therefore
never ran it, and Alembic reported "up to date" while regattas.status,
regattas.results_as_of, results.scoring_code, results.fleet_size and the
identity index were all missing. The scraper and every page that reads a
result failed on the missing columns.

This migration brings any database to the intended schema whichever path
it took: each column and the index are created only when absent, and
results.placement is made nullable only when it is not already. On a
database where 008_results_crew_fleet_status did run, it changes nothing.

It follows 012_resume_sort_order rather than 011 for the same reason the
original problem happened: that migration reached main first and the
production database may already have run it, so anything production has
not run must come after it.

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '013_repair_results_columns'
down_revision = '012_resume_sort_order'
branch_labels = None
depends_on = None

IDENTITY_INDEX = 'idx_result_identity'


def missing_pieces(bind):
    """What 008_results_crew_fleet_status would have created and is not there"""
    inspector = sa.inspect(bind)
    results = {c['name']: c for c in inspector.get_columns('results')}
    regattas = {c['name'] for c in inspector.get_columns('regattas')}
    indexes = {i['name'] for i in inspector.get_indexes('results')}
    return {
        'results.scoring_code': 'scoring_code' not in results,
        'results.fleet_size': 'fleet_size' not in results,
        'results.placement nullable': not results['placement']['nullable'],
        IDENTITY_INDEX: IDENTITY_INDEX not in indexes,
        'regattas.status': 'status' not in regattas,
        'regattas.results_as_of': 'results_as_of' not in regattas,
    }


def upgrade():
    missing = missing_pieces(op.get_bind())
    if not any(missing.values()):
        return

    # Batch mode: plain ALTER on Postgres, copy-and-move on SQLite
    if any(missing[k] for k in ('results.scoring_code', 'results.fleet_size',
                                'results.placement nullable', IDENTITY_INDEX)):
        with op.batch_alter_table('results') as batch:
            if missing['results.placement nullable']:
                batch.alter_column('placement', existing_type=sa.Integer(), nullable=True)
            if missing['results.scoring_code']:
                batch.add_column(sa.Column('scoring_code', sa.String(length=10), nullable=True))
            if missing['results.fleet_size']:
                batch.add_column(sa.Column('fleet_size', sa.Integer(), nullable=True))
            if missing[IDENTITY_INDEX]:
                batch.create_index(IDENTITY_INDEX, ['sailor_id', 'regatta_id', 'division', 'role'],
                                   unique=False)

    if missing['regattas.status'] or missing['regattas.results_as_of']:
        with op.batch_alter_table('regattas') as batch:
            if missing['regattas.status']:
                batch.add_column(sa.Column('status', sa.String(length=20), nullable=True,
                                           server_default='final'))
            if missing['regattas.results_as_of']:
                batch.add_column(sa.Column('results_as_of', sa.DateTime(), nullable=True))


def downgrade():
    # The columns belong to 008_results_crew_fleet_status, whose own
    # downgrade removes them; undoing the repair must not strand a database
    # at 011 without columns the code at 011 already needs.
    pass
