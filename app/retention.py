"""Candidate data retention and erasure.

Candidate emails, names, identities and answers are personal data. Deleting an invite removes everything tied to it: the attempt, every answer, and the activity log, including sign-in events that mention the invite.
"""

from datetime import timedelta

from .db import audit
from .exams import expire_overdue


def purge_invites(cur, invite_ids):
    """Permanently delete invites and all their candidate data. Returns the count."""
    if not invite_ids:
        return 0
    ids = list(invite_ids)
    cur.execute(
        "DELETE FROM audit_events WHERE attempt_id IS NULL AND detail->>'invite_id' = ANY(%s::text[])",
        ([str(i) for i in ids],),
    )
    # attempt_questions and attempt audit_events cascade from attempts.
    cur.execute("DELETE FROM attempts WHERE invite_id = ANY(%s)", (ids,))
    cur.execute("DELETE FROM invites WHERE id = ANY(%s)", (ids,))
    return cur.rowcount


def stale_invite_ids(cur, days):
    """Invites with no activity in `days` days and no exam currently running."""
    cur.execute(
        "SELECT i.id FROM invites i LEFT JOIN attempts a ON a.invite_id = i.id "
        "WHERE i.created_at < now() - %s AND (a.id IS NULL OR "
        "(a.status <> 'in_progress' AND coalesce(a.submitted_at, a.started_at) < now() - %s))",
        (timedelta(days=days), timedelta(days=days)),
    )
    return [r["id"] for r in cur.fetchall()]


def run_retention(cur, days, dry_run=False):
    if dry_run:  # compute the real outcome, then roll it back
        cur.execute("SAVEPOINT retention_dry_run")
        expired = expire_overdue(cur)
        ids = stale_invite_ids(cur, days)
        cur.execute("ROLLBACK TO SAVEPOINT retention_dry_run")
        return {"would_expire_attempts": expired, "would_delete": len(ids)}
    expired = expire_overdue(cur)
    ids = stale_invite_ids(cur, days)
    deleted = purge_invites(cur, ids)
    audit(cur, "system", "retention_purge", detail={"days": days, "deleted_invites": deleted})
    return {"expired_attempts": expired, "deleted_invites": deleted}
