"""Add resume_links.sort_order

Revision ID: 012_resume_sort_order
Revises: 011_resume_link_user_owner
Create Date: 2026-11-04

The owner's chosen default ordering for a shared resume (date, best result,
class, regatta name). Viewers can still re-sort with ?sort=; this is what the
page and the PDF show when they do not. Nullable with no server default:
existing rows read NULL and fall back to date order in utils.clean_resume_sort.

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '012_resume_sort_order'
down_revision = '011_resume_link_user_owner'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('resume_links') as batch:
        batch.add_column(sa.Column('sort_order', sa.String(length=20), nullable=True))


def downgrade():
    with op.batch_alter_table('resume_links') as batch:
        batch.drop_column('sort_order')
