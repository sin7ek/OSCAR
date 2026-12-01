"""Repair verified CD layouts in a new staging folder using CTDB parity."""
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

from mutagen.flac import FLAC, FLACNoHeaderError
from oscar import ctdb_verification as ctdb, verification
from oscar.ripping import RipError


def _command(command, folder):
    try:
        process = subprocess.run(command, cwd=folder, capture_output=True, timeout=180, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RipError("CTDB repair or FLAC conversion did not complete") from exc
    if b"shorter than TOC" in process.stderr:
        raise RipError("Audio is shorter than the saved CD layout")
    return process.stdout


def repair(job_id, target):
    """Prepare a separate split-FLAC copy and verify it against the chosen CTDB reference."""
    if not re.fullmatch(r"[a-f0-9]{8}", target):
        raise RipError("Choose a valid CTDB repair reference")
    directory = verification._safe_job(job_id)
    fd = os.open(directory / ".ctdb.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RipError("CTDB is already checking or repairing this rip") from exc
        return _repair(job_id, directory, target)


def _repair(job_id, directory, target):
    executable = os.environ.get("OSCAR_CTDB_EXECUTABLE", "")
    if not Path(executable).is_absolute():
        raise RipError("CTDB verifier is not configured")
    prior = ctdb.saved_evidence(job_id, directory)
    if not prior or prior[0].get("status") != "no_audio_match":
        raise RipError("Run CTDB verification on this rip before requesting repair")
    report, evidence_hash = prior
    candidate = next((row for row in report.get("repair_targets", []) if row["crc"] == target), None)
    if not candidate or not report.get("toc"):
        raise RipError("The chosen reference has no saved CTDB repair evidence. Run CTDB verification again.")
    cue, hashes, cue_hash, normalized, layout, _ = ctdb._inputs(job_id, directory)
    if layout and layout.startswith("cd_extra_"):
        raise RipError("CTDB Repair currently requires an audio-only CD")
    contents = normalized if normalized is not None else cue.read_text(encoding="utf-8-sig")
    refs = verification._cue_refs(contents)
    plan = json.loads(verification._file_readonly(directory, "plan.json").read_text())
    ctdb.check_audio_geometry(directory, refs, contents, plan.get("toc_string") or "")
    saved = verification.report(job_id)
    tracks = {track["number"]: track for track in saved.get("tracks") or []}
    if (set(tracks) != set(range(1, len(refs) + 1)) or saved.get("ripping_errors") != 0
            or not all(track.get("sha256_matches") and track.get("flac_decodes") for track in tracks.values())):
        raise RipError("Run staging verification before repair. All original files must pass their local checks.")

    repair_id = uuid.uuid4().hex
    destination = directory / ("ctdb-repair-" + repair_id)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".ctdb-repair-") as work:
        root = Path(work)
        source = root / "source"
        output = root / "output"
        source.mkdir()
        output.mkdir()
        source_cue = source / "disc.cue"
        out_cue = output / "disc.cue"
        source_cue.write_text(contents, encoding="utf-8")
        out_cue.write_text(contents, encoding="utf-8")

        audio = {}
        for ref in refs:
            relative = "audio/" + ref
            copied = source / ref
            shutil.copyfile(verification._file_readonly(directory, relative), copied)
            if verification._digest(copied) != hashes[relative]:
                raise RipError("Staged audio differs from its original SHA-256")
            audio[ref] = FLAC(copied).info
        total_samples = sum(stream.total_samples for stream in audio.values())

        raw = _command([executable, "--xml", "repair", str(source_cue), "--target", target], source)
        try:
            result = ctdb._xml_result(raw, "repair_result")
            chosen = [entry for entry in result.findall("entry") if entry.get("used_for_repair") == "true"]
            if (result.get("status") != "repaired"
                    or result.get("samples_written") != str(total_samples)
                    or len(chosen) != 1 or chosen[0].get("crc", "").lower() != target):
                raise ValueError("Repair did not produce the chosen CTDB audio")
            wav = verification._file_readonly(source, "disc_repaired.wav")
            with wave.open(str(wav), "rb") as stream:
                if ((stream.getframerate(), stream.getnchannels(), stream.getsampwidth(), stream.getnframes())
                        != (44100, 2, 2, total_samples)):
                    raise ValueError("Repaired WAV does not match the saved disc length and format")

            cursor = 0
            changed = []
            for number, (ref, original) in enumerate(audio.items(), 1):
                file = output / ref
                end = cursor + original.total_samples
                _command(["flac", "--silent", "--verify", f"--skip={cursor}", f"--until={end}",
                          "-o", str(file), str(wav)], output)
                stream = FLAC(file).info
                if stream.total_samples != original.total_samples or not stream.md5_signature:
                    raise ValueError("Repaired FLAC has an unexpected length or checksum")
                if stream.md5_signature != original.md5_signature:
                    if tracks[number].get("checks_passed"):
                        raise ValueError(f"Repair would alter AccurateRip-confirmed track {number}")
                    changed.append(number)
                cursor = end

            raw_verify = _command([executable, "--xml", "verify", str(out_cue)], output)
            verified = ctdb.parse_result(raw_verify)
            entries = ctdb._xml_result(raw_verify, "verify_result").findall("entry")
            if (verified["status"] != "matched" or verified["toc"] != report["toc"] or not changed
                    or not any(entry.get("crc", "").lower() == target and entry.get("has_errors") == "false"
                               for entry in entries)):
                raise ValueError("Repaired audio did not verify against the exact CTDB reference")
        except (ElementTree.ParseError, EOFError, wave.Error, FLACNoHeaderError, KeyError) as exc:
            raise RipError("CTDB repair returned invalid audio or evidence") from exc

        if verification._digest(cue) != cue_hash or any(
            verification._digest(verification._file_readonly(directory, rel)) != digest
            for rel, digest in hashes.items()
        ):
            raise RipError("Original staging changed during repair")
        record = {"status": "repaired_ctdb_verified", "job_id": job_id, "repair_id": repair_id,
                  "output_directory": str(destination), "changed_tracks": changed,
                  "target": candidate, "verification": verified, "source_ctdb_report_sha256": evidence_hash,
                  "source_cue_sha256": cue_hash, "source_files_sha256": hashes,
                  "output_sha256": {file.name: verification._digest(file) for file in sorted(output.iterdir())},
                  "finished_at": datetime.now(timezone.utc).isoformat()}
        (output / "ctdb-repair-report.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        output.rename(destination)
        return record
