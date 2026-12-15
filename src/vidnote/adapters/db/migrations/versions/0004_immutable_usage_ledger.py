"""immutable usage ledger and append-only job admissions

The usage ledger must survive task deletion (deleting a note never refunds the
quota or the site-wide budget), while job rows stay user-deletable. This revision
decouples them: ``usage_ledger.job_id`` becomes nullable with
``ON DELETE SET NULL (job_id)``, the ledger gains its own workspace FK, and daily
and monthly job caps are counted from the new append-only ``job_admissions`` log.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-14 18:05:00.000000+00:00

"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Heal databases that applied 0003 before the invite backfill was added:
    # any redeemed code must stay exhausted regardless of how often it was used.
    op.execute(
        "UPDATE invite_codes SET uses = GREATEST(uses, 1) "
        "WHERE used_at IS NOT NULL AND uses = 0"
    )

    op.alter_column(
        'usage_ledger', 'job_id',
        existing_type=sa.Uuid(as_uuid=False), nullable=True,
    )
    op.drop_constraint('fk_usage_workspace_job', 'usage_ledger', type_='foreignkey')
    op.create_foreign_key(
        'fk_usage_workspace', 'usage_ledger', 'workspaces',
        ['workspace_id'], ['id'], ondelete='CASCADE',
    )
    # PostgreSQL 15+ column list: only job_id is cleared, the tenant column stays.
    op.create_foreign_key(
        'fk_usage_workspace_job', 'usage_ledger', 'analysis_jobs',
        ['workspace_id', 'job_id'], ['workspace_id', 'id'],
        ondelete='SET NULL (job_id)',
    )

    op.create_table(
        'job_admissions',
        sa.Column('id', sa.Uuid(as_uuid=False), nullable=False),
        sa.Column('workspace_id', sa.Uuid(as_uuid=False), nullable=False),
        sa.Column('owner_id', sa.Uuid(as_uuid=False), nullable=False),
        sa.Column('job_id', sa.Uuid(as_uuid=False), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['owner_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['job_id'], ['analysis_jobs.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'idx_job_admissions_owner_time',
        'job_admissions', ['owner_id', 'created_at'], unique=False,
    )
    op.create_index(
        'idx_job_admissions_workspace_time',
        'job_admissions', ['workspace_id', 'created_at'], unique=False,
    )
    # Existing jobs become their own admission history so caps keep counting them.
    op.execute(
        "INSERT INTO job_admissions (id, workspace_id, owner_id, job_id, created_at) "
        "SELECT gen_random_uuid(), workspace_id, created_by, id, created_at "
        "FROM analysis_jobs"
    )

    op.create_index('idx_auth_throttle_window', 'auth_throttle', ['window_start'], unique=False)
    op.create_index(
        'idx_jobs_deleting', 'analysis_jobs', ['updated_at'], unique=False,
        postgresql_where=sa.text("stage = 'deleting'"),
    )


def downgrade() -> None:
    op.drop_index('idx_jobs_deleting', table_name='analysis_jobs')
    op.drop_index('idx_auth_throttle_window', table_name='auth_throttle')
    op.drop_table('job_admissions')
    op.drop_constraint('fk_usage_workspace_job', 'usage_ledger', type_='foreignkey')
    op.drop_constraint('fk_usage_workspace', 'usage_ledger', type_='foreignkey')
    # Rows whose task was deleted cannot be re-attached; dropping them is the only
    # way back to the old non-null FK, and it happens only on an explicit downgrade.
    op.execute("DELETE FROM usage_ledger WHERE job_id IS NULL")
    op.alter_column(
        'usage_ledger', 'job_id',
        existing_type=sa.Uuid(as_uuid=False), nullable=False,
    )
    op.create_foreign_key(
        'fk_usage_workspace_job', 'usage_ledger', 'analysis_jobs',
        ['workspace_id', 'job_id'], ['workspace_id', 'id'], ondelete='CASCADE',
    )
