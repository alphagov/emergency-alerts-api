"""Add order field for geography type/library display.

Revision ID: 0437_add_area_type_ordering
Revises: 0436_add_area_label_table
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "0437_add_area_type_ordering"
down_revision = "0436_add_area_label_table"


def upgrade():
    op.add_column("geography_type", sa.Column("display_order", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("geography_type", "display_order")
