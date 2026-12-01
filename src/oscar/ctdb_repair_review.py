"""Bring a CTDB-verified repair into the operator-reviewed Go! workflow."""
import fcntl
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from oscar import ctdb_verification as ctdb, ripping, verification, workflow_ledger

REPORT = "ctdb-repair-report.json"
METHOD = "ctdb_repair_exact_reference"
_ID = re.compile(r"[a-f0-9]{32}")
_SHA = re.compile(r"[a-f0-9]{64}")


def _record(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 250_000:
        raise ripping.RipError("Missing or unsafe CTDB repair report")
    return json.loads(path.read_text(encoding="utf-8"))


def _validate(record, job_id, repair_id):
    check = record["verification"]
    crc = record["target"]["crc"]
    if (record["status"] != "repaired_ctdb_verified" or record["job_id"] != job_id
            or record["repair_id"] != repair_id or not re.fullmatch(r"[a-f0-9]{8}", crc)
            or check["status"] != "matched" or not 0 < check["confidence"] <= check["total"]
            or not check.get("toc") or not record["changed_tracks"]):
        raise ripping.RipError("Verified CTDB repair evidence is inconsistent")
    for field in ("source_ctdb_report_sha256", "source_cue_sha256"):
        if not _SHA.fullmatch(record[field]):
            raise ripping.RipError("CTDB repair report is missing source hashes")


def saved(job_id):
    directory = verification._safe_job(job_id)
    copies = []
    for path in sorted(directory.glob("ctdb-repair-*")):
        repair_id = path.name.removeprefix("ctdb-repair-")
        if not _ID.fullmatch(repair_id) or not path.is_dir() or path.is_symlink():
            continue
        try:
            record = _record(path / REPORT)
            _validate(record, job_id, repair_id)
        except (OSError, ValueError, TypeError, KeyError, ripping.RipError):
            continue
        copies.append({key: record[key] for key in ("repair_id", "target", "verification", "changed_tracks")})
    return copies


def evidence(directory, state):
    """Bind the CTDB claim to the exact staged copy before metadata or publish."""
    path = directory / REPORT
    digest = state["ctdb_repair_report_sha256"]
    record = _record(path)
    if verification._digest(path) != digest:
        raise ripping.RipError("CTDB repair report changed")
    _validate(record, state["ctdb_repair_source_job_id"], state["id"])
    files = record["output_sha256"]
    if (state["files_sha256"] != {"audio/" + name: checksum for name, checksum in files.items()
                                 if name != "disc.cue"}
            or verification._digest(verification._file_readonly(directory, "audio/disc.cue")) != files["disc.cue"]):
        raise ripping.RipError("CTDB repair evidence changed")
    return record


def _stage(job_id, repair_id, original, source, destination):
    record = _record(source / REPORT)
    _validate(record, job_id, repair_id)
    cue, original_hashes, cue_hash, normalized, layout, _ = ctdb._inputs(job_id, original)
    if (layout and layout.startswith("cd_extra_")) or record["source_files_sha256"] != original_hashes or (
            record["source_cue_sha256"] != cue_hash):
        raise ripping.RipError("CTDB repair does not belong to this original disc layout")
    layout_text = normalized if normalized is not None else cue.read_text(encoding="utf-8-sig")
    refs = verification._cue_refs(layout_text)
    hashes = record["output_sha256"]
    changed = record["changed_tracks"]
    if (set(hashes) != {"disc.cue", *refs} or any(not _SHA.fullmatch(value) for value in hashes.values())
            or changed != sorted(set(changed)) or any(type(n) is not int or not 1 <= n <= len(refs) for n in changed)):
        raise ripping.RipError("CTDB repair inventory does not match the saved disc")
    plan = _record(original / "plan.json")
    original_state = verification._load_job(original, job_id)
    if original_state["disc_id"] != plan["disc_id"]:
        raise ripping.RipError("Original Disc ID disagrees with the rip plan")

    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".ctdb-review-") as work:
        staging = Path(work) / "job"
        audio = staging / "audio"
        audio.mkdir(parents=True)
        for name, checksum in hashes.items():
            source_path = verification._file_readonly(source, name)
            shutil.copyfile(source_path, audio / name)
            if verification._digest(audio / name) != checksum:
                raise ripping.RipError("CTDB repair file differs from its verified SHA-256: " + name)
        if (audio / "disc.cue").read_text(encoding="utf-8") != layout_text:
            raise ripping.RipError("Repaired CUE differs from the verified original layout")
        shutil.copyfile(source / REPORT, staging / REPORT)
        if _record(staging / REPORT) != record:
            raise ripping.RipError("CTDB repair report changed during staging")
        files = {"audio/" + name: hashes[name] for name in refs}
        now = time.time()
        plan.pop("ctdb_automatic", None)
        ripping._atomic_json(staging / "plan.json", plan)
        ripping._atomic_json(staging / "state.json", {
            "id": repair_id, "status": "needs_verification", "returncode": 0,
            "disc_id": plan["disc_id"], "stable_id": "ctdb_repair",
            "created_at": now, "flac_count": len(files), "files_sha256": files,
            "ctdb_repair_source_job_id": job_id,
            "ctdb_repair_report_sha256": verification._digest(staging / REPORT),
        })
        ripping._atomic_json(staging / "verification-report.json", {
            "job_id": repair_id, "status": "checks_passed", "checked_at": now,
            "verification_method": METHOD, "expected_tracks": len(files), "flac_count": len(files),
            "ripping_errors": 0, "cue": {"found": 1, "references_match": True, "track_references": len(files)},
            "ctdb": {**record["verification"], "method": "ctdb-cli verify after repair"},
            "tracks": [{"number": n, "file": "audio/" + name, "checks_passed": True,
                        "sha256_matches": True, "flac_decodes": True, "accuraterip": {}}
                       for n, name in enumerate(refs, 1)],
            "notes": ["CTDB matched the exact selected repair reference.",
                      "The original rip's AccurateRip results do not describe the repaired output."],
        })
        staging.rename(destination)


def begin(job_id, repair_id):
    if not _ID.fullmatch(repair_id) or repair_id == job_id:
        raise ripping.RipError("Invalid CTDB repair ID")
    original = verification._safe_job(job_id)
    source = original / ("ctdb-repair-" + repair_id)
    destination = original.parent / ("oscar-" + repair_id)
    if source.is_symlink() or not source.is_dir():
        raise ripping.RipError("Saved CTDB repair not found")
    fd = os.open(original / ".ctdb.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not destination.exists() and not destination.is_symlink():
            _stage(job_id, repair_id, original, source, destination)
        folder = verification._safe_job(repair_id)
        state = verification._load_job(folder, repair_id)
        if state.get("ctdb_repair_source_job_id") != job_id:
            raise ripping.RipError("Staging job belongs to another operation")
        evidence(folder, state)
        return workflow_ledger.register(repair_id)
