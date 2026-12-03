"""Oeffentliche Terminbuchung: Anliegen und Themen am Kalendertermin

Revision ID: 59c65cf264fb
Revises: a93a454f884e
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "59c65cf264fb"
down_revision = "a93a454f884e"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("calendar_events") as batch:
        batch.add_column(sa.Column("booking_concern", sa.String(20), nullable=True))
        batch.add_column(sa.Column("booking_topics", sa.String(500), nullable=True))


def downgrade():
    with op.batch_alter_table("calendar_events") as batch:
        batch.drop_column("booking_topics")
        batch.drop_column("booking_concern")
