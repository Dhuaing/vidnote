"""hosted abuse controls: multi-use invites, service flags, configurable active jobs

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-14 17:30:00.000000+00:00

"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


ACTIVE_WHERE = sa.text("status IN ('queued', 'running', 'retrying')")


def upgrade() -> None:
    # The per-user concurrency cap becomes a policy value, so the unique partial
    # index is replaced by a non-unique lookup index. Admission runs under a row
    # lock on the owner and therefore cannot race past the configured slot count.
    op.drop_index(
        'uq_jobs_one_active_per_owner',
        table_name='analysis_jobs',
        postgresql_where=ACTIVE_WHERE,
    )
    op.create_index(
        'idx_jobs_active_owner',
        'analysis_jobs',
        ['created_by'],
        unique=False,
        postgresql_where=ACTIVE_WHERE,
    )

    op.add_column('invite_codes', sa.Column('max_uses', sa.Integer(), server_default='1', nullable=False))
    op.add_column('invite_codes', sa.Column('uses', sa.Integer(), server_default='0', nullable=False))
    # Backfill before any code can consume: an already-redeemed code (used_at set)
    # must stay exhausted, otherwise the upgrade silently reactivates it.
    op.execute("UPDATE invite_codes SET uses = 1 WHERE used_at IS NOT NULL")
    op.create_check_constraint('ck_invite_max_uses', 'invite_codes', 'max_uses >= 1')
    op.create_check_constraint('ck_invite_uses', 'invite_codes', 'uses >= 0 AND uses <= max_uses')

    op.create_table(
        'service_flags',
        sa.Column('key', sa.String(length=64), nullable=False),
        sa.Column('value', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_by', sa.String(length=200), server_default='', nullable=False),
        sa.CheckConstraint('length(key) <= 64', name='ck_service_flags_key_length'),
        sa.PrimaryKeyConstraint('key'),
    )
    op.execute(
        "INSERT INTO service_flags (key, value, updated_at, updated_by) "
        "VALUES ('submissions_paused', false, now(), 'migration') "
        "ON CONFLICT (key) DO NOTHING"
    )


def downgrade() -> None:
    op.drop_table('service_flags')
    op.drop_constraint('ck_invite_uses', 'invite_codes', type_='check')
    op.drop_constraint('ck_invite_max_uses', 'invite_codes', type_='check')
    op.drop_column('invite_codes', 'uses')
    op.drop_column('invite_codes', 'max_uses')
    op.drop_index('idx_jobs_active_owner', table_name='analysis_jobs', postgresql_where=ACTIVE_WHERE)
    # Downgrading requires at most one active job per owner; a busy hosted
    # database refuses rather than silently dropping in-flight jobs.
    op.create_index(
        'uq_jobs_one_active_per_owner',
        'analysis_jobs',
        ['created_by'],
        unique=True,
        postgresql_where=ACTIVE_WHERE,
    )
