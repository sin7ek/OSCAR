"""Durable genre observations and decisions for verified rip jobs."""
from datetime import datetime, timezone
import hashlib
import json
import os
import threading
import time
import uuid

from oscar import archive_genres, web_genre_evidence, workflow_ledger

_REVIEW_PHASES = {"semi_automatic": "RELEASE_ACCEPTED",
                  "best_guess": "RELEASE_REVIEW_PENDING",
                  "secure": "RELEASE_REVIEW_PENDING"}
_SEARCH_LEASE_SECONDS = 180


class GenreReviewError(ValueError):
    pass


def provider():
    if not web_genre_evidence.enabled():
        return None
    return web_genre_evidence.provider_route(os.environ.get("OSCAR_GO_WEB_GENRE_PROVIDER"))


def _eligible(workflow, release_id):
    mode = workflow["identification_mode"]
    if (workflow["phase"] != _REVIEW_PHASES[mode] or workflow["metadata_copy_id"]
            or workflow.get("archived_at")):
        return False
    if mode == "secure":
        return True  # The Secure endpoint independently requires an exact verified medium.
    key = "accepted_release_id" if mode == "semi_automatic" else "proposed_release_id"
    return bool(release_id) and workflow[key] == release_id


def _view(row):
    state = dict(row)
    state["claims"] = json.loads(state["claims"])
    state["selected"] = json.loads(state["selected"])
    return state


def get(job_id, release_id):
    with workflow_ledger._db() as db:
        row = db.execute("SELECT * FROM workflow_genre_evidence WHERE job_id=? AND release_id=?",
                         (job_id, release_id)).fetchone()
        if row is None:
            return None
        if row["status"] == "searching" and row["deadline"] < time.time():
            db.execute("UPDATE workflow_genre_evidence SET status='unavailable' "
                       "WHERE review_id=? AND status='searching'", (row["review_id"],))
            row = db.execute("SELECT * FROM workflow_genre_evidence WHERE review_id=?",
                             (row["review_id"],)).fetchone()
    return _view(row) if row is not None else None


def _automatic_album_genre(item, identity):
    if item["scope"] != "album" or item["scope_basis"] != "explicit_wording":
        return False
    original = item["original_genre"]
    if item["genre"] not in archive_genres.normalize_genres([original]):
        return False
    evidence = web_genre_evidence._key(item["evidence"])
    term = web_genre_evidence._key(original)
    album = web_genre_evidence._key(identity["title"])
    # Accept a direct reference to the named album, or the definite article
    # of an album identified by the search result title.
    return (web_genre_evidence._contains(evidence, album + " is")
            or web_genre_evidence._contains(evidence, "the " + term + " album"))


def _search(review_id, identity, backend, mode):
    try:
        report = web_genre_evidence.preview(identity, backend)
        claims = report["claims"][:40]
        if service := report.get("backend"):
            claims = [{**claim, "backend": service} for claim in claims]
        state = "ready" if any(x["scope"] == "album" for x in claims) else (
            "unavailable" if report["status"] == "analysis_unavailable" else "empty")
    except web_genre_evidence.WebGenreError:
        claims, state = [], "unavailable"
    selected = []
    if mode == "best_guess":
        selected = [
            i for i, item in enumerate(claims)
            if _automatic_album_genre(item, identity)
        ]
        if selected:
            state = "automatic"
        elif state == "ready":
            state = "empty"
    decided_at = datetime.now(timezone.utc).isoformat() if selected else ""
    with workflow_ledger._db() as db:
        db.execute("UPDATE workflow_genre_evidence SET status=?, claims=?, selected=?, decided_at=? "
                   "WHERE review_id=? AND status='searching'",
                   (state, json.dumps(claims), json.dumps(selected), decided_at, review_id))


def start(plan, backend):
    job_id, release_id = plan["job_id"], plan["release_id"]
    fingerprint = plan["fingerprint"]
    with workflow_ledger._db() as db:
        db.execute("BEGIN IMMEDIATE")
        workflow = db.execute("SELECT * FROM workflow_jobs WHERE job_id=?", (job_id,)).fetchone()
        if workflow is None or not _eligible(dict(workflow), release_id):
            raise GenreReviewError("Verified release review is no longer available")
        mode = workflow["identification_mode"]
        if mode == "secure" and plan["medium_match_method"] != "exact_disc_id_and_track_count":
            raise GenreReviewError("Secure web genre review requires an exact disc medium")
        current = db.execute("SELECT * FROM workflow_genre_evidence WHERE job_id=?",
                             (job_id,)).fetchone()
        if current and (current["release_id"], current["base_fingerprint"]) == (release_id, fingerprint):
            return _view(current)
        review_id = uuid.uuid4().hex
        db.execute("DELETE FROM workflow_genre_evidence WHERE job_id=?", (job_id,))
        db.execute("""INSERT INTO workflow_genre_evidence
            (job_id, release_id, base_fingerprint, review_id, provider, status, deadline)
            VALUES (?, ?, ?, ?, ?, 'searching', ?)""",
            (job_id, release_id, fingerprint, review_id, backend, time.time() + _SEARCH_LEASE_SECONDS))
    album = plan["album"]
    identity = {"artist": album["artist"], "title": album["title"],
                "year": (album.get("date") or "")[:4],
                "catalog_number": next(iter(album.get("catalog_numbers") or []), "")}
    threading.Thread(target=_search, args=(review_id, identity, backend, mode),
                     name="oscar-go-genres", daemon=True).start()
    return get(job_id, release_id)


def decide(job_id, release_id, review_id, selected):
    """Commit only IDs from a current, eligible server-owned observation."""
    if len(set(selected)) != len(selected):
        raise GenreReviewError("Duplicate genre selections")
    workflow_ledger.refresh(job_id)
    with workflow_ledger._db() as db:
        db.execute("BEGIN IMMEDIATE")
        workflow = db.execute("SELECT * FROM workflow_jobs WHERE job_id=?", (job_id,)).fetchone()
        row = db.execute("SELECT * FROM workflow_genre_evidence WHERE job_id=? AND release_id=? AND review_id=?",
                         (job_id, release_id, review_id)).fetchone()
        if (not workflow or workflow["identification_mode"] == "best_guess"
                or not _eligible(dict(workflow), release_id) or not row):
            raise GenreReviewError("Genre evidence is stale or the job has advanced")
        state = _view(row)
        if state["status"] in {"approved", "skipped"} and state["selected"] == selected:
            return state
        if state["status"] not in {"searching", "ready", "empty", "unavailable"}:
            raise GenreReviewError("Genre decision has already been recorded")
        if selected and (state["status"] != "ready" or any(
                index < 0 or index >= len(state["claims"])
                or state["claims"][index]["scope"] != "album" for index in selected)):
            raise GenreReviewError("Select only saved album-level proposals")
        db.execute("UPDATE workflow_genre_evidence SET selected=?, status=?, decided_at=? WHERE review_id=?",
                   (json.dumps(selected), "approved" if selected else "skipped",
                    datetime.now(timezone.utc).isoformat(), review_id))
        return _view(db.execute("SELECT * FROM workflow_genre_evidence WHERE review_id=?",
                                (review_id,)).fetchone())


def reopen(job_id):
    """Revisit an accepted release's web genres before archive publication."""
    backend = provider()
    with workflow_ledger._db() as db:
        db.execute("BEGIN IMMEDIATE")
        workflow = workflow_ledger._view(db, job_id)
        if not backend or not workflow["metadata_copy_id"] or not workflow["can_step_back"]:
            raise GenreReviewError("Genre choices can only be changed before archive publication and after tagging stops")
        row = db.execute("SELECT * FROM workflow_genre_evidence WHERE job_id=? AND release_id=?",
                         (job_id, workflow["accepted_release_id"])).fetchone()
        if not row or row["provider"] != backend:
            raise GenreReviewError("No saved genre review for the configured provider")
        state = _view(row)
        if not any(claim["scope"] == "album" for claim in state["claims"]):
            raise GenreReviewError("No album genre proposals to change")
        db.execute("""UPDATE workflow_genre_evidence SET review_id=?, status='ready',
                   selected='[]', decided_at='' WHERE job_id=?""", (uuid.uuid4().hex, job_id))
        db.execute("""UPDATE workflow_jobs SET metadata_copy_id='', metadata_fingerprint='',
                   metadata_release_id='' WHERE job_id=?""", (job_id,))
        workflow_ledger._transition(db, job_id, workflow["phase"], "RELEASE_ACCEPTED",
                                    "operator_reopened_genres_preserved_copy_" + workflow["metadata_copy_id"])
        return workflow_ledger._view(db, job_id)


def enrich(plan, state):
    """Apply a saved choice to its own baseline and fingerprint the entire plan."""
    if (not state or state["status"] not in {"approved", "automatic"}
            or (plan["job_id"], plan["release_id"], plan["fingerprint"]) !=
               (state["job_id"], state["release_id"], state["base_fingerprint"])):
        return plan
    album = plan["album"]
    genres = list(album["genres"])
    seen = {value.casefold() for value in genres}
    applied = []
    for index in state["selected"]:
        item = state["claims"][index]
        genre = item["genre"]
        if genre.casefold() in seen:
            continue
        seen.add(genre.casefold())
        genres.append(genre)
        applied.append({
            "genre": genre, "original_genre": item["original_genre"],
            "evidence": item["evidence"], "url": item["url"],
            "provider": state["provider"], "decision": state["status"],
            **({"backend": item["backend"]} if item.get("backend") else {}),
            "decided_at": state["decided_at"],
        })
    if not applied:
        return plan
    result = {k: v for k, v in plan.items() if k != "fingerprint"}
    result["album"] = {**album, "genres": genres, "web_genre_evidence": applied}
    result["tracks"] = [
        {**track, "tags": {**track["tags"], "GENRE": genres}} for track in plan["tracks"]
    ]
    canonical = json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    result["fingerprint"] = hashlib.sha256(canonical).hexdigest()
    return result
