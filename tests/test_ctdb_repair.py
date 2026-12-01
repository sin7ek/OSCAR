import json
import shutil
import struct
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from oscar import ctdb_repair, ctdb_repair_review, ctdb_verification as ctdb, verification
from oscar.ripping import RipError


def _xml(payload):
    return f'<ctdb xmlns="{ctdb._NAMESPACE}">{payload}</ctdb>'.encode()


def test_ctdb_lists_only_parity_backed_repair_targets():
    evidence = ctdb.parse_result(_xml(
        '<verify_result xmlns="" status="found" confidence="0" total_entries="276" toc="fixture">'
        '<entry crc="12345678" conf="3" has_errors="true" can_recover="false"/>'
        '<entry crc="abcdef01" conf="11" has_errors="true" can_recover="true">'
        '<repair correctable_errors="3" affected_sectors="00:00:25-00:00:26"/></entry></verify_result>'))
    assert evidence["repair_targets"] == [{"crc": "abcdef01", "confidence": 11,
                                          "correctable_errors": 3, "affected_sectors": "00:00:25-00:00:26"}]


@pytest.mark.skipif(not shutil.which("flac"), reason="FLAC encoder unavailable")
@pytest.mark.parametrize("reject", ["", "confirmed track", "exact CTDB reference"])
def test_split_flac_repair_verifies_exact_reference_and_preserves_input(tmp_path, monkeypatch, reject):
    job = "a" * 32
    directory = tmp_path / ("oscar-" + job)
    audio = directory / "audio"
    audio.mkdir(parents=True)
    monkeypatch.setenv("OSCAR_RIP_ROOT", str(tmp_path))
    monkeypatch.setenv("OSCAR_CTDB_EXECUTABLE", "/fixture/ctdb-cli")
    original_report = verification.report
    monkeypatch.setattr(verification, "report", lambda _: {
        "ripping_errors": 0, "tracks": [
            {"number": number, "checks_passed": number == 1, "sha256_matches": True, "flac_decodes": True}
            for number in (1, 2)]})

    def wav(path, samples):
        with wave.open(str(path), "wb") as stream:
            stream.setparams((2, 2, 44100, 0, "NONE", "not compressed"))
            stream.writeframes(b"".join(struct.pack("<hh", n, n) * (588 * 2) for n in samples))

    hashes = {}
    cue = audio / "fixture.cue"
    with cue.open("w") as stream:
        for i in (1, 2):
            input_path = tmp_path / f"{i}.wav"
            wav(input_path, [i])
            name = f"0{i} - Track.flac"
            subprocess.run(["flac", "--silent", "-o", str(audio / name), str(input_path)], check=True)
            hashes["audio/" + name] = verification._digest(audio / name)
            stream.write(f'FILE "{name}" WAVE\n TRACK 0{i} AUDIO\n INDEX 01 00:00:00\n')

    disc_id = "d" * 28
    (directory / "plan.json").write_text(json.dumps(
        {"disc_id": disc_id, "track_count": 2, "toc_string": "1 2 154 150 152"}))
    (directory / "state.json").write_text(json.dumps({
        "id": job, "disc_id": disc_id, "status": "needs_verification", "returncode": 0, "files_sha256": hashes}))
    report = _xml('<verify_result xmlns="" status="found" confidence="0" total_entries="4" toc="fixture">'
                  '<entry crc="abcdef01" conf="4" has_errors="true" can_recover="true">'
                  '<repair correctable_errors="2" affected_sectors="2-3"/></entry></verify_result>')
    ctdb.verify(job, runner=lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=report, stderr=b""))
    run = ctdb_repair._command

    def fake_ctdb(args, folder):
        if args[0] == "flac":
            return run(args, folder)
        if args[2] == "repair":
            assert args[-2:] == ["--target", "abcdef01"]
            wav(folder / "disc_repaired.wav", [9 if reject == "confirmed track" else 1, 3])
            return _xml('<repair_result xmlns="" status="repaired" samples_written="2352">'
                        '<entry crc="abcdef01" used_for_repair="true"/></repair_result>')
        crc = "00000000" if reject else "abcdef01"
        return _xml('<verify_result xmlns="" status="found" confidence="4" total_entries="4" toc="fixture">'
                    f'<entry crc="{crc}" has_errors="false"/></verify_result>')

    monkeypatch.setattr(ctdb_repair, "_command", fake_ctdb)
    if reject:
        with pytest.raises(ValueError, match=reject):
            ctdb_repair.repair(job, "abcdef01")
        assert not list(directory.glob("ctdb-repair-*"))
    else:
        result = ctdb_repair.repair(job, "abcdef01")
        assert result["changed_tracks"] == [2]
        output = Path(result["output_directory"])
        assert (output / "disc.cue").read_text() == cue.read_text()
        assert (output / "ctdb-repair-report.json").is_file()
        assert set(result["output_sha256"]) == {"01 - Track.flac", "02 - Track.flac", "disc.cue"}
        from oscar import workflow_ledger
        from oscar.settings import OscarSettings

        monkeypatch.setattr(verification, "report", original_report)
        monkeypatch.setattr(workflow_ledger, "discover_settings",
                            lambda: OscarSettings(identification_mode="best_guess"))
        monkeypatch.setenv("OSCAR_WORKFLOW_DB", str(tmp_path / "workflow.sqlite3"))
        repair_id = result["repair_id"]
        assert ctdb_repair_review.saved(job)[0]["repair_id"] == repair_id
        changed_file = output / "02 - Track.flac"
        verified_bytes = changed_file.read_bytes()
        changed_file.write_bytes(b"tampered")
        with pytest.raises(RipError, match="SHA-256"):
            ctdb_repair_review.begin(job, repair_id)
        changed_file.write_bytes(verified_bytes)
        state = ctdb_repair_review.begin(job, repair_id)
        assert state["job_id"] == repair_id
        assert state["phase"] == "RELEASE_REVIEW_PENDING"
        assert state["identification_mode"] == "semi_automatic"
        assert ctdb_repair_review.begin(job, repair_id)["phase"] == "RELEASE_REVIEW_PENDING"
        report = verification.report(repair_id)
        assert report["status"] == "checks_passed"
        assert report["ctdb"]["confidence"] == 4
        assert all(not track["accuraterip"] for track in report["tracks"])
        staged = verification._safe_job(repair_id)
        assert (staged / ctdb_repair_review.REPORT).read_bytes() == (output / ctdb_repair_review.REPORT).read_bytes()
        (staged / ctdb_repair_review.REPORT).write_text("{}")
        with pytest.raises(RipError):
            verification.report(repair_id)
    assert all(verification._digest(directory / rel) == sha for rel, sha in hashes.items())
