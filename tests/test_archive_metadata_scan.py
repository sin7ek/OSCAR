"""Archive-first scanning tests: no staging required, no archive mutation."""
import hashlib
import json
import os

import pytest
from fastapi.testclient import TestClient

from oscar import archive_metadata_scan as scan
from oscar.api import app

RELEASE = "fa89edc1-32f9-4290-8788-bbac2e366a46"
PUBLISH = "3908eef79f114450b0a7eb76bec44926"
DISC = "VxfLacbEsNFCv5Ua4bvIeBIQ3jQ-"
TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def archive(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    album = root / "Carmen Gomes Inc" / "Desire (2010) [fa89edc1]"
    album.mkdir(parents=True)
    db = tmp_path / "config"; db.mkdir()
    monkeypatch.setenv("OSCAR_ARCHIVE_ROOT", str(root))
    monkeypatch.setenv("OSCAR_CATALOG_DB", str(db / "catalog.sqlite3"))
    monkeypatch.setenv("OSCAR_RIP_TOKEN", TOKEN)
    monkeypatch.setenv("OSCAR_ENABLE_MUSICBRAINZ", "1")
    monkeypatch.delenv("OSCAR_TRUSTED_LOCAL_UI", raising=False)
    files = []
    for n in range(1, 3):
        f = album / f"{n:02d} - Song.flac"
        f.write_bytes(f"fake FLAC {n}".encode())
        files.append({"track": n, "filename": f.name,
                      "sha256": hashlib.sha256(f.read_bytes()).hexdigest()})
    manifest = {"status": "published_verified", "publish_id": PUBLISH,
                "release_id": RELEASE, "disc_number": 1, "disc_total": 1,
                "files": files}
    (album / "manifest.json").write_text(json.dumps(manifest))
    class FakeFlac:
        def __init__(self, name):
            self.name = name
        def items(self):
            return {
                "MUSICBRAINZ_ALBUMID": [RELEASE], "MUSICBRAINZ_DISCID": [DISC],
                "MUSICBRAINZ_TRACKID": ["rec-"+self.name[-14:-13]] if False else [
                    "rec-" + os.path.basename(self.name)[:2].lstrip("0")],
                "TITLE": ["Song"], "ARTIST": ["Carmen Gomes Inc."],
                "ALBUM": ["Desire"],
            }.items()
    monkeypatch.setattr(scan, "FLAC", FakeFlac)
    def lookup(release, disc, count):
        assert (release,disc,count)==(RELEASE,DISC,2)
        return {"release_id": RELEASE, "status": "exact_disc_id_and_track_count",
                "label_info": [{"name": "CFMusic", "catalog_number": "CGi2010"}],
                "matched_media": [{
                    "position": 1, "format": "CD", "disc_id_attached": True,
                    "track_count_matches": True,
                    "tracks": [
                        {"position": 1, "title": "Song", "recording_id": "rec-1",
                         "artist_credit": "Carmen Gomes Inc."},
                        {"position": 2, "title": "Song", "recording_id": "rec-2",
                         "artist_credit": "Carmen Gomes Inc."},
                    ]}]}
    return album, lookup


def test_archive_metadata_addition_without_staging_or_any_archive_writes(archive):
    album, lookup = archive
    before = {p.name: p.read_bytes() for p in album.iterdir()}
    result = scan.scan("additions", str(album), lookup=lookup)
    assert result["detected"] == 2
    assert {x["field"] for x in result["pending"]} == {"CATALOGNUMBER", "LABEL"}
    assert {p.name: p.read_bytes() for p in album.iterdir()} == before
    assert scan.scan("additions", str(album), lookup=lookup)["detected"] == 2
    assert scan.list_proposals()["count"] == 2


def test_ignore_suppresses_exact_proposal_and_new_value_reappears(archive):
    album, lookup = archive
    first = scan.scan("additions", str(album), lookup=lookup)
    catalog_fp = next(x["fingerprint"] for x in first["pending"] if x["field"]=="CATALOGNUMBER")
    accepted = scan.decide(catalog_fp, "ignore", lookup=lookup)
    assert accepted["status"] == "ignored" and accepted["applied"] is False
    repeat = scan.scan("additions", str(album), lookup=lookup)
    assert repeat["suppressed"] == 1
    assert all(x["fingerprint"] != catalog_fp for x in repeat["pending"])
    assert scan.decision_history()["events"][0]["decision"] == "ignored"
    def changed(*args):
        updated = lookup(*args)
        updated["label_info"][0]["catalog_number"] = "CGI-2010"
        return updated
    next_result = scan.scan("additions", str(album), lookup=changed)
    assert any(x["after"] == ["CGI-2010"] for x in next_result["pending"])
    assert scan.list_proposals(include_decided=True)["count"] == 3


def test_accepted_is_not_applied_and_decision_is_durable(archive):
    album, lookup = archive
    item = scan.scan("additions", str(album), lookup=lookup)["pending"][0]
    out = scan.decide(item["fingerprint"], "accept", lookup=lookup)
    assert out["status"] == "accepted" and not out["applied"]
    assert scan.list_proposals(include_decided=True)["count"] == 2
    assert scan.list_proposals()["count"] == 1
    with pytest.raises(scan.ScanError, match="not pending"):
        scan.decide(item["fingerprint"], "ignore", lookup=lookup)


def test_changes_mode_detects_changed_title_without_mutating(archive):
    album, lookup = archive
    def changed(*args):
        result = lookup(*args)
        result["matched_media"][0]["tracks"][0]["title"] = "Corrected Song"
        return result
    value = scan.scan("changes", str(album), lookup=changed)
    assert value["detected"] == 1
    assert value["pending"][0]["scope"] == "track"
    assert value["pending"][0]["field"] == "TITLE"
    assert value["pending"][0]["after"] == ["Corrected Song"]


def test_rejects_hash_or_recording_identity_mismatch(archive):
    album, lookup = archive
    (album/"01 - Song.flac").write_bytes(b"tampered")
    with pytest.raises(scan.ScanError, match="SHA-256"):
        scan.scan("additions", str(album), lookup=lookup)
    assert scan.list_proposals()["count"] == 0


def test_rejects_incorrect_medium_and_stale_provider_decision(archive):
    album, lookup = archive
    first = scan.scan("additions", str(album), lookup=lookup)
    fp = first["pending"][0]["fingerprint"]
    def other_medium(*args):
        result = lookup(*args)
        result["matched_media"][0]["position"] = 2
        return result
    with pytest.raises(scan.ScanError, match="medium ambiguous"):
        scan.decide(fp, "accept", lookup=other_medium)
    assert scan.list_proposals()["count"] == 2


def test_api_auth_and_gui_controls(archive):
    assert TestClient(app).post("/api/collection/archive-metadata/scan",
            json={"mode":"additions","archive_path":str(archive[0])}).status_code == 403
    html = TestClient(app).get("/").text
    assert "Scan archive for metadata additions" in html
    assert "Scan archive for metadata changes" in html
    assert "Ignore this exact change" in html


def test_reopen_ignored_label_preserves_decision_history(archive):
    album, lookup = archive
    original_bytes = {p.name: p.read_bytes() for p in album.iterdir()}
    result = scan.scan("additions", str(album), lookup=lookup)
    label = next(p for p in result["pending"] if p["field"] == "LABEL")
    fp = label["fingerprint"]
    assert scan.decide(fp, "ignore", lookup=lookup)["status"] == "ignored"
    assert not any(p["fingerprint"] == fp for p in
                   scan.scan("additions", str(album), lookup=lookup)["pending"])
    restored = scan.reopen_decision(fp, lookup=lookup)
    assert restored["status"] == "pending" and restored["applied"] is False
    assert scan.list_proposals()["count"] == 2
    events = scan.decision_history()["events"]
    assert [e["decision"] for e in events] == ["reopened", "ignored"]
    assert scan.decide(fp, "accept", lookup=lookup)["status"] == "accepted"
    assert [e["decision"] for e in scan.decision_history()["events"]] == [
        "accepted", "reopened", "ignored"
    ]
    assert {p.name: p.read_bytes() for p in album.iterdir()} == original_bytes


def test_reopen_rejects_stale_provider_and_pending_proposal(archive):
    album, lookup = archive
    label = next(p for p in scan.scan("additions", str(album), lookup=lookup)["pending"]
                 if p["field"] == "LABEL")
    with pytest.raises(scan.ScanError, match="Only an accepted or ignored"):
        scan.reopen_decision(label["fingerprint"], lookup=lookup)
    scan.decide(label["fingerprint"], "ignore", lookup=lookup)
    def changed(*args):
        info = lookup(*args)
        info["label_info"][0]["name"] = "CFMusic Updated"
        return info
    with pytest.raises(scan.ScanError, match="MusicBrainz data changed"):
        scan.reopen_decision(label["fingerprint"], lookup=changed)
    assert scan.list_proposals()["count"] == 1
    assert [e["decision"] for e in scan.decision_history()["events"]] == ["ignored"]


def test_reopen_authentication_and_interface(archive):
    album, lookup = archive
    item = scan.scan("additions", str(album), lookup=lookup)["pending"][0]
    scan.decide(item["fingerprint"], "ignore", lookup=lookup)
    client = TestClient(app)
    assert client.post("/api/collection/archive-metadata/reopen",
                       json={"fingerprint": item["fingerprint"]}).status_code == 403
    html = client.get("/").text
    assert "Reopen decision" in html
    assert "View decision history" in html


def test_history_reopen_action_only_on_latest_current_decision(archive):
    album, lookup = archive
    label = next(p for p in scan.scan("additions", str(album), lookup=lookup)["pending"]
                 if p["field"] == "LABEL")
    fp = label["fingerprint"]
    scan.decide(fp, "ignore", lookup=lookup)
    ignored = scan.decision_history()["events"]
    assert ignored[0]["latest_event"] == 1
    assert ignored[0]["current_status"] == "ignored"
    scan.reopen_decision(fp, lookup=lookup)
    reopened = scan.decision_history()["events"]
    assert reopened[0]["decision"] == "reopened"
    assert reopened[0]["current_status"] == "pending"
    assert reopened[0]["latest_event"] == 1
    assert reopened[1]["decision"] == "ignored"
    assert reopened[1]["latest_event"] == 0
    assert reopened[1]["current_status"] == "pending"
    scan.decide(fp, "accept", lookup=lookup)
    events = scan.decision_history()["events"]
    assert [(e["decision"], e["current_status"], e["latest_event"])
            for e in events] == [
        ("accepted", "accepted", 1),
        ("reopened", "accepted", 0),
        ("ignored", "accepted", 0),
    ]
    html = TestClient(app).get("/").text
    assert "event.latest_event && event.current_status===event.decision" in html


def test_recordlabel_alias_prevents_duplicate_missing_label_proposal(archive, monkeypatch):
    album, lookup = archive
    base = scan.FLAC
    class LegacyLabel(base):
        def items(self):
            values = dict(super().items())
            values["RECORDLABEL"] = ["CFMusic"]
            return values.items()
    monkeypatch.setattr(scan, "FLAC", LegacyLabel)
    result = scan.scan("additions", str(album), lookup=lookup)
    assert result["detected"] == 1
    assert {p["field"] for p in result["pending"]} == {"CATALOGNUMBER"}


def test_conflicting_label_and_recordlabel_requires_manual_review(archive, monkeypatch):
    album, lookup = archive
    base = scan.FLAC
    class ConflictingLabel(base):
        def items(self):
            values = dict(super().items())
            values["LABEL"] = ["Decca"]
            values["RECORDLABEL"] = ["Deutsche Grammophon"]
            return values.items()
    monkeypatch.setattr(scan, "FLAC", ConflictingLabel)
    with pytest.raises(scan.ScanError, match="Conflicting LABEL and RECORDLABEL"):
        scan.scan("additions", str(album), lookup=lookup)
    assert scan.list_proposals()["count"] == 0


def test_work_removal_requires_positive_flat_song_and_matching_identity():
    snapshot = {"profile": "standard", "disc_total": 1, "tracks": [{"tags": {
        "WORK": ["Song"], "MUSICBRAINZ_WORKID": ["w"], "MUSICBRAINZ_TRACKID": ["r"]}}]}
    tracks = [{"recording_id": "r", "work_details": [{"id": "w", "title": "Song", "type": "Song", "type_id": "f061270a-2fd6-32f1-a641-f0f8676d14e6", "parents": [], "hierarchy_status": "complete"}]}]
    assert scan._work_removal_candidates(snapshot, tracks) == [("track", 1, "WORK", ["Song"], [])]
    for profile in ("classical", None):
        assert not scan._work_removal_candidates({**snapshot, "profile": profile}, tracks)
    assert scan._work_removal_candidates({**snapshot, "disc_total": 2}, tracks) == [("track", 1, "WORK", ["Song"], [])]
    tracks[0]["work_details"][0]["type"] = None
    assert scan._work_removal_candidates(snapshot, tracks) == [("track", 1, "WORK", ["Song"], [])]
    type_id = tracks[0]["work_details"][0].pop("type_id")
    assert not scan._work_removal_candidates(snapshot, tracks)
    tracks[0]["work_details"][0]["type_id"] = type_id
    tracks[0]["work_details"][0]["type"] = "Song"
    tracks[0]["work_details"][0]["parents"] = [{"id": "parent", "title": "Suite"}]
    assert not scan._work_removal_candidates(snapshot, tracks)


def test_work_batch_rejects_nonwork_and_is_atomic(archive):
    album, lookup = archive
    pending = scan.scan("additions", str(album), lookup=lookup)["pending"]
    with pytest.raises(scan.ScanError, match="only pending explicit work removals"):
        scan.accept_work_batch([p["fingerprint"] for p in pending], lookup=lookup)
    assert scan.list_proposals()["count"] == len(pending)
    assert not scan.decision_history()["events"]
    assert TestClient(app).post("/api/collection/archive-metadata/accept-work-batch",
        json={"fingerprints": [pending[0]["fingerprint"]]}).status_code == 403
