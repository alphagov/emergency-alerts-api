"""Add source area type to geography polygons.

Revision ID: 0435_add_polygon_area_type
Revises: 0434_adjust_area_tables
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "0435_add_polygon_area_type"
down_revision = "0434_adjust_area_tables"


def upgrade():
    op.add_column("geography_polygons", sa.Column("area_type", sa.String(), nullable=True))


def downgrade():
    op.drop_column("geography_polygons", "area_type")
