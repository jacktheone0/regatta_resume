"""
Migration 013 repairs a database that Alembic believed was current while
the results-quality columns (migration 008_results_crew_fleet_status) had
never been created -- the state production was in after two branches'
migrations were merged out of order.
"""
import sqlalchemy as sa
from flask_migrate import stamp, upgrade

# The head before the repair: what Alembic believed the database was at
PREVIOUS_HEAD = '012_resume_sort_order'

REPAIRED = {
    'results': {'scoring_code', 'fleet_size'},
    'regattas': {'status', 'results_as_of'},
}


def columns(db, table):
    return {c['name'] for c in sa.inspect(db.engine).get_columns(table)}


def indexes(db, table):
    return {i['name'] for i in sa.inspect(db.engine).get_indexes(table)}


def break_schema(db):
    """Put the tables in the state production was in: stamped at the previous head, columns absent"""
    with db.engine.begin() as conn:
        conn.execute(sa.text('DROP INDEX IF EXISTS idx_result_identity'))
        for table, names in REPAIRED.items():
            for name in sorted(names):
                conn.execute(sa.text(f'ALTER TABLE {table} DROP COLUMN {name}'))
    db.session.remove()


def test_repair_adds_the_missing_columns_and_index(app, db):
    db.session.execute(sa.text(
        "INSERT INTO sailors (name, name_normalized) VALUES ('Jane Doe', 'jane doe')"))
    db.session.execute(sa.text(
        "INSERT INTO regattas (name, start_date, external_id) VALUES ('Old', '2025-06-01', 'x1')"))
    db.session.execute(sa.text(
        "INSERT INTO results (sailor_id, regatta_id, placement) VALUES (1, 1, 3)"))
    db.session.commit()
    break_schema(db)
    assert not REPAIRED['results'] & columns(db, 'results')
    assert not REPAIRED['regattas'] & columns(db, 'regattas')

    stamp(revision=PREVIOUS_HEAD)
    upgrade()

    assert REPAIRED['results'] <= columns(db, 'results')
    assert REPAIRED['regattas'] <= columns(db, 'regattas')
    assert 'idx_result_identity' in indexes(db, 'results')

    # Existing rows survive, read back through the models the app uses
    from models import Regatta, Result
    result = Result.query.one()
    assert result.placement == 3 and result.fleet_size is None and result.scoring_code is None
    assert Regatta.query.one().status == 'final'      # server default for rows already there


def test_repair_is_a_no_op_on_a_correct_schema(app, db):
    before = (columns(db, 'results'), columns(db, 'regattas'), indexes(db, 'results'))
    stamp(revision=PREVIOUS_HEAD)
    upgrade()
    assert (columns(db, 'results'), columns(db, 'regattas'), indexes(db, 'results')) == before
    upgrade()   # and again, now stamped at 013
    assert (columns(db, 'results'), columns(db, 'regattas'), indexes(db, 'results')) == before


def test_chain_has_one_head_and_includes_the_repair(app):
    from alembic.script import ScriptDirectory
    with app.app_context():
        config = app.extensions['migrate'].migrate.get_config()
    script = ScriptDirectory.from_config(config)
    assert len(script.get_heads()) == 1
    chain = [rev.revision for rev in script.walk_revisions()]   # head first
    assert chain.index('013_repair_results_columns') < chain.index('012_resume_sort_order')
    # Both 008s are in the one line, results-quality applied first
    assert chain.index('008_add_user_identity') < chain.index('008_results_crew_fleet_status')
