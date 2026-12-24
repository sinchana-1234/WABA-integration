"""campaign tables, and cost/status columns for alerts

Matches the agreed schema file whatsapp_notify_schema_postgresql.sql (version 0002).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def _time(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    # Alert tables: Meta's message status, cost tracking and the threshold that was crossed.
    op.add_column('whatsapp_notifications', sa.Column('meta_message_status', sa.String(length=40), nullable=True))
    op.add_column('whatsapp_notifications', sa.Column('pricing_category', sa.String(length=20), nullable=True))
    op.add_column('whatsapp_notifications', sa.Column('billable', sa.Boolean(), nullable=True))
    op.add_column('processed_alerts', sa.Column('alert_threshold', sa.Float(), nullable=True))

    op.create_table(
        'campaigns',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('template_name', sa.String(length=100), nullable=False),
        sa.Column('template_language', sa.String(length=15), nullable=False),
        sa.Column('coupon_code', sa.String(length=50), nullable=True),
        sa.Column('template_parameters', postgresql.JSONB(), nullable=True),
        sa.Column('header_media_url', sa.String(length=500), nullable=True),
        sa.Column('audience_filter', postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column('sender_phone_number_id', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        _time('scheduled_at'),
        sa.Column('created_by', sa.BigInteger(), nullable=False),
        sa.Column('approved_by', sa.BigInteger(), nullable=True),
        _time('approved_at'),
        _time('created_at', nullable=False),
        _time('updated_at', nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint("status IN ('DRAFT','SCHEDULED','RUNNING','PAUSED','COMPLETED','CANCELLED')",
                           name='ck_campaign_status'),
    )

    op.create_table(
        'campaign_recipients',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('campaign_id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('skip_reason', sa.String(length=40), nullable=True),
        sa.Column('phone_last4', sa.String(length=4), nullable=True),
        sa.Column('country_code', sa.String(length=4), nullable=True),
        sa.Column('consent_reference', sa.String(length=100), nullable=True),
        sa.Column('wamid', sa.String(length=128), nullable=True),
        sa.Column('meta_message_status', sa.String(length=40), nullable=True),
        sa.Column('attempt_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        _time('next_attempt_at', nullable=False),
        _time('lease_expires_at'),
        _time('expires_at', nullable=False),
        sa.Column('last_error_code', sa.Integer(), nullable=True),
        sa.Column('last_error_detail', sa.String(length=300), nullable=True),
        sa.Column('pricing_category', sa.String(length=20), nullable=True),
        sa.Column('billable', sa.Boolean(), nullable=True),
        _time('created_at', nullable=False),
        _time('submitted_at'),
        _time('accepted_at'),
        _time('sent_at'),
        _time('delivered_at'),
        _time('read_at'),
        _time('failed_at'),
        _time('updated_at', nullable=False),
        sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('campaign_id', 'user_id', name='uq_campaign_recipient_user'),
        sa.UniqueConstraint('wamid'),
    )
    op.create_index('ix_campaign_recipient_queue', 'campaign_recipients', ['status', 'next_attempt_at'])
    op.create_index('ix_campaign_recipient_frequency', 'campaign_recipients', ['user_id', 'sent_at'])
    op.create_index('ix_campaign_recipient_report', 'campaign_recipients', ['campaign_id', 'status'])

    op.create_table(
        'campaign_recipient_events',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('campaign_recipient_id', sa.UUID(), nullable=False),
        sa.Column('from_status', sa.String(length=16), nullable=True),
        sa.Column('to_status', sa.String(length=16), nullable=False),
        sa.Column('detail', sa.String(length=300), nullable=True),
        _time('at', nullable=False),
        sa.ForeignKeyConstraint(['campaign_recipient_id'], ['campaign_recipients.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_campaign_recipient_event_recipient', 'campaign_recipient_events', ['campaign_recipient_id'])

    op.create_table(
        'marketing_opt_outs',
        sa.Column('phone_hash', sa.String(length=64), nullable=False),
        sa.Column('source', sa.String(length=20), nullable=False),
        _time('opted_out_at', nullable=False),
        sa.PrimaryKeyConstraint('phone_hash'),
    )

    op.add_column('whatsapp_status_events', sa.Column('campaign_recipient_id', sa.UUID(), nullable=True))
    op.create_foreign_key('fk_status_event_campaign_recipient', 'whatsapp_status_events',
                          'campaign_recipients', ['campaign_recipient_id'], ['id'])
    op.create_index('ix_whatsapp_status_events_campaign_recipient_id', 'whatsapp_status_events',
                    ['campaign_recipient_id'])


def downgrade() -> None:
    op.drop_index('ix_whatsapp_status_events_campaign_recipient_id', table_name='whatsapp_status_events')
    op.drop_constraint('fk_status_event_campaign_recipient', 'whatsapp_status_events', type_='foreignkey')
    op.drop_column('whatsapp_status_events', 'campaign_recipient_id')
    op.drop_table('marketing_opt_outs')
    op.drop_table('campaign_recipient_events')
    op.drop_table('campaign_recipients')
    op.drop_table('campaigns')
    op.drop_column('processed_alerts', 'alert_threshold')
    op.drop_column('whatsapp_notifications', 'billable')
    op.drop_column('whatsapp_notifications', 'pricing_category')
    op.drop_column('whatsapp_notifications', 'meta_message_status')