"""initial notification tables

Revision ID: 0001
Revises: 
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('alert_sync_state',
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('cursor', sa.String(length=200), nullable=False),
    sa.Column('baseline_cursor', sa.String(length=200), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('source')
    )
    op.create_table('processed_alerts',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('source_alert_id', sa.String(length=64), nullable=False),
    sa.Column('patient_id', sa.BigInteger(), nullable=False),
    sa.Column('glucose_level', sa.String(length=32), nullable=True),
    sa.Column('glucose_value', sa.Float(), nullable=True),
    sa.Column('alert_created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('recorded_doctor_id', sa.BigInteger(), nullable=True),
    sa.Column('recorded_dha_id', sa.BigInteger(), nullable=True),
    sa.Column('decision', sa.String(length=32), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('source', 'source_alert_id', name='uq_processed_alert_source_id')
    )
    op.create_table('whatsapp_opt_outs',
    sa.Column('phone_hash', sa.String(length=64), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('opted_out_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('phone_hash')
    )
    op.create_table('whatsapp_notifications',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('processed_alert_id', sa.BigInteger(), nullable=False),
    sa.Column('patient_id', sa.BigInteger(), nullable=False),
    sa.Column('glucose_level', sa.String(length=32), nullable=False),
    sa.Column('recipient_user_id', sa.BigInteger(), nullable=True),
    sa.Column('recipient_role', sa.String(length=10), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('skip_reason', sa.String(length=40), nullable=True),
    sa.Column('template_name', sa.String(length=100), nullable=True),
    sa.Column('template_language', sa.String(length=15), nullable=True),
    sa.Column('phone_last4', sa.String(length=4), nullable=True),
    sa.Column('consent_reference', sa.String(length=100), nullable=True),
    sa.Column('disclosure_reference', sa.String(length=100), nullable=True),
    sa.Column('wamid', sa.String(length=128), nullable=True),
    sa.Column('attempt_count', sa.Integer(), nullable=False),
    sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_error_code', sa.Integer(), nullable=True),
    sa.Column('last_error_detail', sa.String(length=300), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('accepted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('delivered_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('read_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('failed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['processed_alert_id'], ['processed_alerts.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('wamid')
    )
    op.create_index('ix_notification_cooldown', 'whatsapp_notifications', ['recipient_user_id', 'patient_id', 'glucose_level', 'created_at'], unique=False)
    op.create_index('ix_notification_queue', 'whatsapp_notifications', ['status', 'next_attempt_at'], unique=False)
    op.create_index('uq_notification_alert_missing_role', 'whatsapp_notifications', ['processed_alert_id', 'recipient_role'], unique=True, postgresql_where=sa.text('recipient_user_id IS NULL'))
    op.create_index('uq_notification_alert_recipient', 'whatsapp_notifications', ['processed_alert_id', 'recipient_user_id'], unique=True, postgresql_where=sa.text('recipient_user_id IS NOT NULL'))
    op.create_table('notification_events',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('notification_id', sa.UUID(), nullable=False),
    sa.Column('from_status', sa.String(length=16), nullable=True),
    sa.Column('to_status', sa.String(length=16), nullable=False),
    sa.Column('detail', sa.String(length=300), nullable=True),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['notification_id'], ['whatsapp_notifications.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_notification_event_notification', 'notification_events', ['notification_id'], unique=False)
    op.create_table('whatsapp_status_events',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('dedupe_key', sa.String(length=200), nullable=False),
    sa.Column('wamid', sa.String(length=128), nullable=False),
    sa.Column('notification_id', sa.UUID(), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('error_code', sa.Integer(), nullable=True),
    sa.Column('event_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('matched', sa.Boolean(), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('received_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['notification_id'], ['whatsapp_notifications.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('dedupe_key')
    )
    op.create_index(op.f('ix_whatsapp_status_events_wamid'), 'whatsapp_status_events', ['wamid'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_whatsapp_status_events_wamid'), table_name='whatsapp_status_events')
    op.drop_table('whatsapp_status_events')
    op.drop_index('ix_notification_event_notification', table_name='notification_events')
    op.drop_table('notification_events')
    op.drop_index('uq_notification_alert_recipient', table_name='whatsapp_notifications', postgresql_where=sa.text('recipient_user_id IS NOT NULL'))
    op.drop_index('uq_notification_alert_missing_role', table_name='whatsapp_notifications', postgresql_where=sa.text('recipient_user_id IS NULL'))
    op.drop_index('ix_notification_queue', table_name='whatsapp_notifications')
    op.drop_index('ix_notification_cooldown', table_name='whatsapp_notifications')
    op.drop_table('whatsapp_notifications')
    op.drop_table('whatsapp_opt_outs')
    op.drop_table('processed_alerts')
    op.drop_table('alert_sync_state')
