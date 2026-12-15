"""Hosted account deletion: media files, sessions, throttle buckets and all rows."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.engine import Engine

from vidnote.adapters.db.accounts import normalize_email
from vidnote.adapters.db.core import (
    WorkspaceRepository,
    analysis_jobs,
    auth_throttle,
    sessions,
    users,
    workspaces,
)


class ConfirmationMismatch(Exception):
    """Deletion requires typing the account email exactly."""


class AccountDeletionService:
    """Hard delete for the invited beta; production keeps a 7-day cleanup window."""

    def __init__(self, engine: Engine, store) -> None:
        self.engine, self.store = engine, store

    def delete(self, *, user: dict, confirm_email: str) -> dict:
        if normalize_email(confirm_email or "") != normalize_email(user["email"]):
            raise ConfirmationMismatch()

        deleted_jobs = 0
        for workspace in WorkspaceRepository(self.engine).list_for_owner(owner_user_id=user["id"]):
            with self.engine.connect() as conn:
                job_ids = list(conn.execute(
                    select(analysis_jobs.c.id).where(analysis_jobs.c.workspace_id == workspace["id"])
                ).scalars())
            for job_id in job_ids:
                try:
                    self.store.remove_job_files(workspace["id"], job_id)
                except OSError:
                    # The orphan reconciler sweeps leftovers by mtime; never block deletion.
                    pass
            deleted_jobs += len(job_ids)
            try:
                self.store.remove_workspace_tree(workspace["id"])
            except OSError:
                pass
            with self.engine.begin() as conn:
                # Cascades: jobs -> media_objects / knowledge / usage ledger.
                conn.execute(delete(workspaces).where(workspaces.c.id == workspace["id"]))

        with self.engine.begin() as conn:
            conn.execute(delete(auth_throttle).where(
                auth_throttle.c.bucket == f"login:email:{normalize_email(user['email'])}"))
            conn.execute(delete(sessions).where(sessions.c.user_id == user["id"]))
            conn.execute(delete(users).where(users.c.id == user["id"]))
        return {"deleted_jobs": deleted_jobs}
