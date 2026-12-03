"""Buero-Link: fruehere Adressen leiten weiter (office_booking_aliases)

Revision ID: a93a454f884e
Revises: fd39707a5bf5
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "a93a454f884e"
down_revision = "fd39707a5bf5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "office_booking_aliases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("page_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(40), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["page_id"], ["office_booking_pages.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", name="uq_office_booking_aliases_slug"),
    )
    op.create_index("ix_office_booking_aliases_page_id", "office_booking_aliases", ["page_id"])
    op.create_index("ix_office_booking_aliases_tenant_id", "office_booking_aliases", ["tenant_id"])


def downgrade():
    op.drop_index("ix_office_booking_aliases_tenant_id", table_name="office_booking_aliases")
    op.drop_index("ix_office_booking_aliases_page_id", table_name="office_booking_aliases")
    op.drop_table("office_booking_aliases")
