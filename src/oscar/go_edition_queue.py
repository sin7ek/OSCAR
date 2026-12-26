"""Resume verified Semi Automatic release discovery independently of the Go tab."""
import logging
import os
import sqlite3
import time

from oscar import go_controller, musicbrainz, ripping, workflow_ledger

_LOG = logging.getLogger(__name__)


def enabled():
    return os.environ.get("OSCAR_ENABLE_METADATA_WORKER") == "1" and musicbrainz.lookup_enabled()


def _claim(now):
    with workflow_ledger._db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT jobs.job_id, COALESCE(queue.attempts, 0) AS attempts
            FROM workflow_jobs jobs
            LEFT JOIN workflow_edition_lookup queue USING (job_id)
            WHERE jobs.identification_mode = 'semi_automatic' AND jobs.archived_at = ''
              AND jobs.proposed_release_id = ''
              AND jobs.phase IN ('RIP_IN_PROGRESS', 'VERIFICATION_PENDING', 'RELEASE_REVIEW_PENDING')
              AND (queue.job_id IS NULL OR (queue.status IN ('waiting', 'retrying', 'running')
                                           AND queue.next_at <= ?))
            ORDER BY COALESCE(queue.next_at, 0), jobs.created_at
            LIMIT 1
        """, (now,)).fetchone()
        if row is None:
            return None
        lease = now + 300
        db.execute("""
            INSERT INTO workflow_edition_lookup(job_id, status, attempts, next_at)
            VALUES (?, 'running', ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET status = 'running', next_at = excluded.next_at
        """, (row["job_id"], row["attempts"], lease))
        return row["job_id"], row["attempts"], lease


def process_one(*, now=None):
    """Claim one job. Only verified staging jobs issue a provider request."""
    now = time.time() if now is None else now
    claimed = _claim(now)
    if claimed is None:
        return False
    job_id, attempts, lease = claimed
    status, delay = "review_required", 0
    try:
        workflow = workflow_ledger.refresh(job_id)
        if workflow["archived_at"] or workflow["proposed_release_id"]:
            status = "complete"
        elif workflow["phase"] in {"RIP_IN_PROGRESS", "VERIFICATION_PENDING"}:
            status, delay = "waiting", 30
        elif workflow["phase"] == "RELEASE_REVIEW_PENDING":
            result = go_controller._discover_release(job_id, workflow, ripping.status(job_id))
            status = {"semi_release_review": "complete",
                      "missing_release": "unresolved"}.get(result["action"], "review_required")
        else:
            status = "complete"
    except musicbrainz.MusicBrainzError as exc:
        if musicbrainz.is_transient_error(exc):
            attempts += 1
            status, delay = "retrying", min(900, 90 * 2 ** min(attempts - 1, 4))
        else:
            _LOG.info("Edition lookup for %s needs review: %s", job_id, exc)
    except (go_controller.GoError, ripping.RipError, workflow_ledger.WorkflowError, OSError, ValueError):
        _LOG.info("Edition lookup could not read staging job %s", job_id, exc_info=True)
    with workflow_ledger._db() as db:
        db.execute("""
            UPDATE workflow_edition_lookup SET status = ?, attempts = ?, next_at = ?
            WHERE job_id = ? AND next_at = ?
        """, (status, attempts, now + delay, job_id, lease))
    return True


def worker_loop(stop):
    while not stop.is_set():
        try:
            processed = process_one()
        except (OSError, sqlite3.Error, workflow_ledger.WorkflowError):
            _LOG.exception("Go edition lookup queue unavailable")
            processed = False
        stop.wait(1 if processed else 10)
