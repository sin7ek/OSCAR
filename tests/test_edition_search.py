import pytest

from oscar import edition_search as search


@pytest.mark.parametrize("conflict, linked", [(False, False), (False, True), (True, True)])
def test_discogs_link_and_pressing_evidence_rank_musicbrainz_candidates(monkeypatch, conflict, linked):
    first = "e410a90a-d96c-3ac1-a65c-ac947016ffb1"
    other = "6bca182b-7155-4240-8dec-222b45ad545e"
    barcode = "3259180002527"
    disc_id = "a" * 28
    monkeypatch.setenv("OSCAR_ENABLE_MUSICBRAINZ", "1")
    monkeypatch.setenv("OSCAR_DISCOGS_PAT", "fixture-token")
    monkeypatch.setattr(search.ripping, "status", lambda _: {
        "status": "needs_verification", "disc_id": disc_id})
    from oscar import go_controller
    monkeypatch.setattr(go_controller, "_source_plan", lambda _: {
        "disc_id": disc_id, "toc_string": "1 2 450 150 300"})
    monkeypatch.setattr(search.musicbrainz, "lookup_releases", lambda *_: {
        "releases": [{"id": other, "title": "Équinoxe", "barcode": "80002529"}]})
    monkeypatch.setattr(search.musicbrainz, "search_release_candidates", lambda **_: {
        "releases": [{"id": first, "title": "Équinoxe", "artist": "Jean Michel Jarre",
                      "country": "CA",
                      "barcode": "99999999" if conflict else barcode,
                      "labels": [{"catalog_number": "800 025-2"}]}]})
    monkeypatch.setattr(search, "_discogs_candidates", lambda *_: {"releases": [{
        "id": 4709815, "title": "Equinoxe", "artist": "Jean-Michel Jarre",
        "country": "Germany", "barcodes": ["3 259180 002527"],
        "catalog_numbers": ["800 025-2"], "variants": [{"variant": "Variant 1",
                                    "comparison": {"Matrix / Runout": "matches"}}]}]})
    monkeypatch.setattr(search, "_discogs_links", lambda _: {first: {4709815}} if linked else {})
    result = search.search("a" * 32, catalog="800 025-2", barcode=barcode,
                           matrix="800 025-2 02", mastering_sid="", mould_sid="")
    assert (result["discogs_status"], result["discogs_count"]) == ("searched", 1)
    assert result["recommended"] == (None if conflict else first)
    release = next(row for row in result["releases"] if row["id"] == first)
    assert release["country"] == "CA"
    assert release["discogs"][0]["country"] == "Germany"
    assert release["discogs"][0]["link"] == (
        "MusicBrainz URL relation" if linked else "Shared artist, title, barcode and catalog number")


@pytest.mark.parametrize("fixture", ["roxy", "boombastic", "telephone"])
def test_explain_pressing_match_and_ranking(fixture, tmp_path, monkeypatch):
    from oscar import go_controller

    job = "a" * 32
    disc_id = "b" * 28
    stage = tmp_path / ("oscar-" + job)
    stage.mkdir()
    monkeypatch.setenv("OSCAR_RIP_ROOT", str(tmp_path))
    monkeypatch.setenv("OSCAR_ENABLE_MUSICBRAINZ", "1")
    monkeypatch.setenv("OSCAR_DISCOGS_PAT", "fixture-token")
    monkeypatch.setattr(search.ripping, "status", lambda _: {
        "status": "needs_verification", "disc_id": disc_id})
    monkeypatch.setattr(go_controller, "_source_plan",
                        lambda _: {"disc_id": disc_id, "toc_string": "1 2 450 150 300"})
    # Simplified identifiers and rankings reproducing the observed cases without live lookups.
    is_roxy = fixture == "roxy"
    first, second = "a" * 8 + "-1234-1234-1234-" + "0" * 12, "b" * 8 + "-1234-1234-1234-" + "0" * 12
    barcode, catalog, matrix, provider = {
        "roxy": ("5012985300629", "EGCD6", "EGCD6 175341 02 %", "EGCD6 175341 03 %"),
        "boombastic": ("724384015824", "CDV2782", "S 840158 01 EMI SWINDON 1-1-24-NL", "S 840158 01"),
        "telephone": ("1234567890123", "ABC123", "020 8691 2121", "020 8691 2121"),
    }[fixture]
    label = "Matrix / Runout"
    details = search.discogs_readonly.compare_pressing_identifier(label, matrix, [provider])
    matching = details["status"] in {"exact", "normalized"}
    entry = {"id": first, "barcode": barcode, "labels": [{"catalog_number": catalog}], "title": fixture}
    alternative = {**entry, "id": second}
    monkeypatch.setattr(search.musicbrainz, "lookup_releases", lambda *_: {
        "releases": [] if is_roxy else [entry, alternative]})
    monkeypatch.setattr(search.musicbrainz, "search_release_candidates",
                        lambda **q: {"releases": [entry, alternative] if "matrix_runout" not in q else []})
    monkeypatch.setattr(search, "_discogs_candidates", lambda *_: {"releases": [{
        "id": 123, "variants": [{"variant": "Variant 1",
                                 "comparison": {label: "matches" if matching else "differs"},
                                 "identifier_details": {label: details}}]}]})
    links = {first: {123}}
    if not is_roxy:
        links[second] = {123}
    monkeypatch.setattr(search, "_discogs_links", lambda _: links)
    found = search.search(job, catalog=catalog, barcode=barcode, matrix=matrix, mastering_sid="", mould_sid="")
    candidate = found["releases"][0]
    assert candidate["id"] == first
    assert found["recommended"] == (first if is_roxy else None)
    assert ("leads" if is_roxy else "tie") in found["ranking_summary"]
    assert candidate["ranking"]["rank"] == 1
    assert 8 not in [factor["points"] for factor in candidate["ranking"]["factors"]]
    saved = search.edition_provenance.for_release(stage, job, disc_id, first)
    provenance = "\n".join(search.edition_provenance.render(saved))
    assert "Candidate rank: #1" in provenance
    assert "entered " + matrix in provenance
    assert "documented " + provider in provenance
    assert {"roxy": "differs from all", "boombastic": "partial matrix match",
            "telephone": "telephone-like matrix marking"}[fixture] in provenance


def test_jagged_little_pill_direct_link_breaks_shared_identifiers_tie(monkeypatch, tmp_path):
    from oscar import go_controller

    selected = "fbf0a5ee-f9ef-3077-a38a-f990a1b9c8eb"
    other = "0838ba20-a571-4b3c-8c0c-a31436d373b3"
    release = {"title": "Jagged Little Pill", "artist": "Alanis Morissette",
               "barcode": "093624590125", "labels": [{"catalog_number": "9362-45901-2"}]}
    job, disc_id = "a" * 32, "2qmvzriCoOe3IioseaY0r.gkuLU-"
    (tmp_path / ("oscar-" + job)).mkdir()
    monkeypatch.setenv("OSCAR_RIP_ROOT", str(tmp_path))
    monkeypatch.setenv("OSCAR_ENABLE_MUSICBRAINZ", "1")
    monkeypatch.setenv("OSCAR_DISCOGS_PAT", "fixture-token")
    monkeypatch.setattr(search.ripping, "status", lambda _: {
        "status": "needs_verification", "disc_id": disc_id})
    monkeypatch.setattr(go_controller, "_source_plan",
                        lambda _: {"disc_id": disc_id, "toc_string": "1 13 450 150 300"})
    assert search.musicbrainz._documented_discogs_ids({"relations": [
        {"url": {"resource": "https://www.discogs.com/release/443973-Alanis-Morissette"}},
        {"url": {"resource": "https://www.discogs.com/master/31513"}},
    ]}) == [443973]
    search.edition_provenance.save(job, disc_id, "disc_lookup", [
        {**release, "id": selected, "discogs_release_ids": [443973]},
        {**release, "id": other},
    ])

    def unavailable(*args, **kwargs):
        raise search.musicbrainz.MusicBrainzError("MusicBrainz HTTP 503")

    monkeypatch.setattr(search.musicbrainz, "lookup_releases", unavailable)
    monkeypatch.setattr(search.musicbrainz, "search_release_candidates", unavailable)
    monkeypatch.setattr(search, "_discogs_links", unavailable)
    monkeypatch.setattr(search, "_discogs_candidates", lambda *_: {"releases": [{
        "id": 443973, "title": "Jagged Little Pill", "artist": "Alanis Morissette",
        "barcodes": ["093624590125"], "catalog_numbers": ["9362-45901-2"],
        "variants": [{"variant": "Variant 14", "comparison": {
            "Matrix / Runout": "matches", "Mastering SID Code": "matches", "Mould SID Code": "matches",
        }}],
    }]})
    result = search.search(job, catalog="9362-45901-2", barcode="093624590125",
                           matrix="936245901-2.2 WME", mastering_sid="IFPI L011",
                           mould_sid="IFPI 0545", discogs_release="443973")
    assert result["recommended"] == selected
    assert {row["id"] for row in result["releases"]} == {selected, other}
    assert result["releases"][0]["discogs"][0]["link"] == "MusicBrainz URL relation"
    assert result["releases"][0]["score"] - result["releases"][1]["score"] == 5
