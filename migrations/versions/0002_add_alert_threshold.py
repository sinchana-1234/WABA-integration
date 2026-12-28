"""add alert threshold to processed alerts

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable, no default: existing rows and alerts sent without a threshold stay valid.
    op.add_column('processed_alerts', sa.Column('alert_threshold', sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column('processed_alerts', 'alert_threshold')
