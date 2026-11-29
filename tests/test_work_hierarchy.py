"""Conservative classical work hierarchy regression cases.

These fixtures are synthetic, reflecting user-provided track titles and credited
performers; MusicBrainz parent links here are simulated, not verified live data.
"""
from oscar.work_hierarchy import group_tracks, work_details
from oscar.boxsets import parse_release_media


def rel(parent_id: str, parent_title: str):
    return {"target-type": "work", "type": "parts", "direction": "backward",
            "work": {"id": parent_id, "title": parent_title}}


def recording(work_id, title, parents=None):
    return {"id": "rec-"+work_id, "relations": [
        {"target-type": "work", "type": "performance",
         "work": {"id": work_id, "title": title, "relations": parents or []}}
    ]}


def get_track(number, title, rec):
    return {"number": str(number), "position": number, "title": title,
            "work_details": work_details(rec)}


def test_savall_water_music_suite_group_when_explicit_parent_rels_present():
    a = get_track(1, "Water Music, Suite I: Prélude",
                  recording("wm-1", "Prélude", [rel("suite-i", "Water Music, Suite I")]))
    b = get_track(2, "Water Music, Suite I: Menuet I",
                  recording("wm-2", "Menuet I", [rel("suite-i", "Water Music, Suite I")]))
    groups = group_tracks([a, b])
    assert len(groups) == 1
    assert groups[0]["parent_work_id"] == "suite-i"
    assert groups[0]["tracks"] == ["1", "2"]


def test_tchaikovsky_symphony_movements_group_when_explicit_parent():
    a = get_track(1, "Symphony no. 5: I. Andante – Allegro con anima",
                  recording("t-1", "I. Andante – Allegro con anima",
                            [rel("symph-5", "Symphony no. 5 in E minor, op. 64")]))
    b = get_track(2, "Symphony no. 5: II. Andante cantabile",
                  recording("t-2", "II. Andante cantabile",
                            [rel("symph-5", "Symphony no. 5 in E minor, op. 64")]))
    assert group_tracks([a,b])[0]["parent_work_title"].startswith("Symphony no. 5")


def test_not_guessing_from_track_titles():
    a = get_track(1, "Symphony no. 5: I", recording("t-1", "I"))
    b = get_track(2, "Symphony no. 5: II", recording("t-2", "II"))
    groups = group_tracks([a, b])
    assert len(groups) == 2
    assert all(g["source"] == "ungrouped" for g in groups)


def test_multi_parent_ambiguous_stays_ungrouped():
    track = get_track(1, "Mixed work", recording(
        "mix", "Mixed", [rel("parent-a", "Suite A"), rel("parent-b", "Suite B")]
    ))
    assert group_tracks([track])[0]["source"] == "ungrouped"


def test_non_contiguous_parent_is_not_merged_across_other_work():
    tracks = [
        get_track(1, "One", recording("a", "A", [rel("s1", "Suite 1")])),
        get_track(2, "Other", recording("b", "B")),
        get_track(3, "Three", recording("c", "C", [rel("s1", "Suite 1")]))
    ]
    assert len(group_tracks(tracks)) == 3


def test_reversed_parts_relation_is_not_parent():
    work = recording("w", "Mov", [{
        "target-type": "work", "type": "parts", "direction": "forward",
        "work": {"id": "child", "title": "Child"}
    }])
    assert work_details(work)[0]["parents"] == []


def test_medium_includes_hierarchy_without_assigning_release_edition():
    from oscar.classical import recording_roles
    disc_id = "sT6cTPp0_qZRfvu1jHQ8VBNx.X4-"
    payload = {"id":"release", "title":"Example","media":[{"position":1, "track-count":2,
        "discs":[{"id":disc_id}], "tracks":[
            {"position":1,"number":"1","title":"Prélude",
             "recording":recording("w1","Prélude",[rel("water","Water Music")])},
            {"position":2,"number":"2","title":"Menuet",
             "recording":recording("w2","Menuet",[rel("water","Water Music")])}
        ]}]}
    result = parse_release_media(payload,disc_id,2)
    assert result["requires_review"]
    medium = result["matched_media"][0]
    assert medium["work_groups"][0]["tracks"] == ["1", "2"]
    assert medium["tracks"][0]["work_details"][0]["id"] == "w1"


def test_display_classification_preserves_explicit_nonclassical_parent():
    from oscar.work_hierarchy import classify_work_display
    works = work_details(recording("part", "Part I", [rel("whole", "Electronic suite")]))
    assert classify_work_display(works) == {"status": "structured", "display": True}


def test_work_type_identity_and_standalone_classical():
    from oscar.work_hierarchy import classify_work_display
    rec = recording("work", "Prelude")
    rec["relations"][0]["work"].update({"type": "Prelude", "type-id": "fixture-type-id"})
    works = work_details(rec)
    assert works[0]["type_id"] == "fixture-type-id"
    assert classify_work_display(works)["display"] is True


def test_recursive_work_lookup_and_failure():
    from oscar.work_hierarchy import enrich_work, classify_work_display
    data = {"a": {"id": "a", "type": "Song", "relations": [rel("b", "Cycle")]},
            "b": {"id": "b", "relations": [rel("c", "Whole")]},
            "c": {"id": "c", "relations": []}}
    resolved = enrich_work({"id": "a"}, data.get)
    assert resolved["hierarchy_status"] == "complete"
    assert resolved["ancestor_ids"] == ["b", "c"]
    assert classify_work_display([resolved])["display"]
    data["c"]["relations"] = [rel("a", "Song")]
    assert enrich_work({"id": "a"}, data.get)["hierarchy_status"] == "incomplete"
    assert enrich_work({"id": "missing"}, data.get)["hierarchy_status"] == "incomplete"


def test_medium_enrichment_reuses_work_lookup_and_respects_budget():
    from oscar.boxsets import enrich_medium_works
    first = "11111111-1111-4111-8111-111111111111"
    second = "22222222-2222-4222-8222-222222222222"
    calls = []
    def fetch(request, **kwargs):
        identity = request.full_url.split("/work/")[1].split("?")[0]
        calls.append(identity)
        return {"id": identity, "type": "Song", "relations": []}
    tracks = [{"number": str(i), "work_details": [{"id": identity, "title": "Song"}]}
              for i, identity in enumerate([first, first, second], 1)]
    result = {"matched_media": [{"tracks": tracks}]}
    enrich_medium_works(result, fetch=fetch, budget=1)
    assert calls == [first]
    assert [t["work_details"][0]["hierarchy_status"] for t in tracks] == ["complete", "complete", "incomplete"]


def test_official_work_type_identity_overrides_missing_label_and_rejects_conflicts():
    from oscar.work_hierarchy import classify_work_display, SONG_TYPE_ID, SYMPHONY_TYPE_ID
    assert classify_work_display([{"type_id": SONG_TYPE_ID}])["status"] == "flat_song"
    assert classify_work_display([{"type_id": SYMPHONY_TYPE_ID}])["display"]
    assert classify_work_display([{"type_id": SONG_TYPE_ID, "type": "Symphony"}])["status"] == "ambiguous"
    assert classify_work_display([{"type_id": "unknown", "type": "Song"}])["status"] == "unresolved"
