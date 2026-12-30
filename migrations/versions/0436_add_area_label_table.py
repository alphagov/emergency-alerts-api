"""Create geography_type_label table

Revision ID: 0436_add_area_label_table
Revises: 0435_add_polygon_area_type
Create Date: 2026-12-17
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0436_add_area_label_table"
down_revision = "0435_add_polygon_area_type"


def upgrade():
    op.create_table(
        "geography_type_label",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "geography_type_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "fieldname",
            sa.Text(),
            nullable=False,
        ),
        sa.Column(
            "fieldvalue",
            sa.Text(),
            nullable=False,
        ),
        sa.Column(
            "level",
            sa.Integer(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["geography_type_id"],
            ["geography_type.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "geography_type_id",
            "fieldname",
            "level",
            name="uq_geography_type_label_type_fieldname_level",
        ),
    )


def downgrade():
    op.drop_table("geography_type_label")
