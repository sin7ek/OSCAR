"""Explicit MusicBrainz work hierarchy, kept separate from display-title heuristics.

Only an explicit work-to-work 'parts' relationship supports a parent grouping.
No parsing of punctuation, opus numbers or roman numerals into inferred works.
"""
from collections import defaultdict


def parent_works(work: dict) -> list[dict]:
    """Get parent works from relations on the *child* work."""
    result = []
    for rel in work.get("relations") or []:
        if not isinstance(rel, dict) or rel.get("target-type") != "work":
            continue
        relationship = rel.get("type")
        direction = rel.get("direction")
        # MusicBrainz 'parts' relation is child -> parent when backward.
        if not (relationship == "parts" and direction == "backward"):
            continue
        target = rel.get("work") or {}
        if not isinstance(target, dict) or not target.get("id"):
            continue
        parent = {
            "id": target["id"],
            "title": target.get("title"),
            "source": "musicbrainz_work_relation",
        }
        if parent not in result:
            result.append(parent)
    return result


def work_details(recording: dict) -> list[dict]:
    """Preserve exactly linked work plus verified parent links."""
    works = []
    for rel in recording.get("relations") or []:
        if not isinstance(rel, dict) or rel.get("target-type") != "work":
            continue
        if rel.get("type") not in {"performance", "recording of"}:
            continue
        child = rel.get("work") or {}
        if not isinstance(child, dict) or not child.get("id"):
            continue
        obj = {
            "id": child["id"],
            "title": child.get("title"),
            "relationship": rel.get("type"),
            "type": child.get("type"),
            "type_id": child.get("type-id"),
            "parents": parent_works(child),
        }
        if obj not in works:
            works.append(obj)
    return works


def group_tracks(tracks: list[dict]) -> list[dict]:
    """Group contiguous tracks sharing an explicitly linked parent work MBID.

    A multi-work recording, missing relationship, or discontinuous group stays
    separate to avoid silently merging independent compositions.
    """
    sections: list[dict] = []
    for track in tracks:
        works = track.get("work_details") or []
        key = None
        title = None
        if len(works) == 1 and len(works[0].get("parents") or []) == 1:
            parent = works[0]["parents"][0]
            key = parent["id"]
            title = parent.get("title")
        if key and sections and sections[-1]["parent_work_id"] == key:
            sections[-1]["tracks"].append(track["number"])
            sections[-1]["track_titles"].append(track.get("title"))
            continue
        sections.append({
            "parent_work_id": key,
            "parent_work_title": title,
            "source": "musicbrainz_work_relation" if key else "ungrouped",
            "tracks": [track["number"]],
            "track_titles": [track.get("title")],
        })
    return sections


# Explicit composition types, not album genre or title heuristics. Unknown
# provider types are kept as evidence and never silently classified as songs.
_CLASSICAL_TYPES = frozenset({"symphony", "sonata", "concerto", "opera", "ballet",
    "suite", "oratorio", "cantata", "mass", "requiem", "fugue", "étude", "etude",
    "prelude", "nocturne", "string quartet", "symphonic poem", "motet"})


# Official examples: https://musicbrainz.org/doc/MusicBrainz_API/Examples
SONG_TYPE_ID = "f061270a-2fd6-32f1-a641-f0f8676d14e6"
SYMPHONY_TYPE_ID = "174314aa-0aa4-30cf-96a6-50b281d8d208"
WORK_TYPES_BY_ID = {SONG_TYPE_ID: "song", SYMPHONY_TYPE_ID: "symphony"}


def classify_work_display(works: list[dict], *, classical_context: bool = False) -> dict:
    """Conservative first pass; preserve MBIDs even when display is suppressed.

    An explicit single parent is sufficient outside classical music too. Multiple
    linked works or parents require review rather than a guessed grouping.
    Type IDs are retained alongside provider labels; unknown IDs are not guessed.
    """
    if not works:
        return {"status": "no_work", "display": False}
    if len(works) != 1 or len(works[0].get("parents") or []) > 1:
        return {"status": "ambiguous", "display": classical_context}
    work = works[0]
    if len(work.get("parents") or []) == 1:
        return {"status": "structured", "display": True}
    if work.get("has_parts"):
        return {"status": "structured", "display": True}
    label = str(work.get("type") or "").strip().casefold()
    type_id = str(work.get("type_id") or "").lower()
    kind = WORK_TYPES_BY_ID.get(type_id, label)
    if type_id in WORK_TYPES_BY_ID and label and label != kind:
        return {"status": "ambiguous", "display": classical_context or kind in _CLASSICAL_TYPES or label in _CLASSICAL_TYPES}
    if kind in _CLASSICAL_TYPES or classical_context:
        return {"status": "classical_standalone", "display": True}
    if kind == "song" and (not type_id or type_id == SONG_TYPE_ID) and work.get("hierarchy_status") != "incomplete":
        return {"status": "flat_song", "display": False}
    return {"status": "unresolved", "display": False}


def enrich_work(work, lookup, *, max_depth=6):
    """Resolve the explicit parent graph; never interpret a failed lookup as absence."""
    def visit(node, depth, chain):
        identity = node.get("id")
        if not identity or identity in chain or depth > max_depth:
            return False, []
        try:
            payload = lookup(identity)
        except (ValueError, RuntimeError, OSError):
            return False, []
        if not isinstance(payload, dict) or payload.get("id") != identity or not isinstance(payload.get("relations"), list):
            return False, []
        parents = parent_works(payload)
        node.update({"type": payload.get("type"), "type_id": payload.get("type-id"),
                     "parents": parents, "has_parts": any(isinstance(r, dict) and r.get("type") == "parts"
                     and r.get("target-type") == "work" and r.get("direction") == "forward"
                     for r in payload["relations"])})
        complete = True
        ancestors = []
        for parent in parents:
            ok, further = visit(parent, depth + 1, chain | {identity})
            complete = complete and ok
            ancestors.extend([parent["id"], *further])
        return complete, list(dict.fromkeys(ancestors))
    result = dict(work)
    complete, ancestors = visit(result, 0, set())
    result["hierarchy_status"] = "complete" if complete else "incomplete"
    result["ancestor_ids"] = ancestors
    return result
