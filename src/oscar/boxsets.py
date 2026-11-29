"""Read-only release medium/tracklist identification.

Never infer the disc number from number of tracks alone: a matching Disc ID
must be explicitly attached to a medium on the selected MusicBrainz release.
"""
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from oscar import musicbrainz as mb
from oscar.archive_genres import musicbrainz_genres
from oscar.classical import recording_roles
from oscar.work_hierarchy import group_tracks, work_details, enrich_work

RELEASE_ID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\Z")
DISC_ID = re.compile(r"[A-Za-z0-9._-]{28}\Z")


def _artist_credit(parts):
    if not isinstance(parts, list):
        return ""
    return "".join(
        part.get("name", "") + part.get("joinphrase", "")
        if isinstance(part, dict) else str(part)
        for part in parts
    )


def parse_release_media(payload: dict, disc_id: str, track_count: int) -> dict:
    """Extract exact medium matches while retaining mismatches for review."""
    media = payload.get("media") or []
    results = []
    for medium in media:
        discs = medium.get("discs") or []
        linked = any(isinstance(d, dict) and d.get("id") == disc_id for d in discs)
        tracks = medium.get("tracks") or []
        reported_count = medium.get("track-count", len(tracks))
        if not isinstance(reported_count, int):
            reported_count = len(tracks)
        results.append({
            "position": medium.get("position"),
            "title": medium.get("title"),
            "format": medium.get("format"),
            "medium_id": medium.get("id"),
            "disc_id_attached": linked,
            "track_count": reported_count,
            "track_count_matches": reported_count == track_count,
            "tracks": [
                {
                    "position": t.get("position"),
                    "release_track_id": t.get("id"),
                    "number": t.get("number"),
                    "title": t.get("title") or (t.get("recording") or {}).get("title"),
                    "artist_credit": _artist_credit(t.get("artist-credit") or (t.get("recording") or {}).get("artist-credit", [])),
                    **recording_roles(t.get("recording") or {}),
                    "work_details": work_details(t.get("recording") or {}),
                    "recording_id": (t.get("recording") or {}).get("id"),
                    "length_ms": t.get("length"),
                }
                for t in tracks if isinstance(t, dict)
            ],
        })
        results[-1]["work_groups"] = group_tracks(results[-1]["tracks"])
    matched = [m for m in results if m["disc_id_attached"]]
    fully_matching = [m for m in matched if m["track_count_matches"]]
    if len(fully_matching) == 1:
        status = "exact_disc_id_and_track_count"
    elif matched:
        status = "review_disc_id_or_count_ambiguity"
    else:
        status = "no_exact_medium_match"
    return {
        "release_id": payload.get("id"),
        "release_title": payload.get("title"),
        "album_artist": _artist_credit(payload.get("artist-credit") or []),
        "date": payload.get("date"),
        "country": payload.get("country"),
        "barcode": payload.get("barcode"),
        "genres": musicbrainz_genres(payload),
        "genre_source": "musicbrainz_release" if musicbrainz_genres(payload) else "",
        "label_info": [
            {"name": (info.get("label") or {}).get("name"),
             "catalog_number": info.get("catalog-number")}
            for info in (payload.get("label-info") or []) if isinstance(info, dict)
        ],
        "disc_id": disc_id,
        "total_media": len(media),
        "status": status,
        "requires_review": True,
        "matched_media": matched,
        # Preserve full server-derived media for a separately operator-approved,
        # unambiguous single-CD fallback. Never infer multi-disc position by count.
        "all_media": results,
        "all_media_summary": [
            {
                "position": m["position"], "title": m["title"],
                "track_count": m["track_count"], "disc_id_attached": m["disc_id_attached"],
            }
            for m in results
        ],
    }


def lookup_release_medium(release_id: str, disc_id: str, track_count: int, opener=None,
                          *, fetch=None) -> dict:
    if not RELEASE_ID.fullmatch(release_id):
        raise mb.MusicBrainzError("Invalid release MBID")
    if not DISC_ID.fullmatch(disc_id):
        raise mb.MusicBrainzError("Invalid Disc ID")
    if not isinstance(track_count, int) or not 1 <= track_count <= 99:
        raise mb.MusicBrainzError("Invalid track count")
    url = ("https://musicbrainz.org/ws/2/release/" +
           urllib.parse.quote(release_id, safe="") + "?" +
           urllib.parse.urlencode({"inc": "recordings+artist-credits+discids+labels+genres+recording-level-rels+work-rels+work-level-rels+artist-rels", "fmt": "json"}))
    request = urllib.request.Request(url, headers={
        "User-Agent": mb._UA, "Accept": "application/json",
    })
    from oscar.mb_client import fetch_json
    fetch = fetch or fetch_json
    payload = fetch(request, opener=opener, timeout=18, max_bytes=8_000_000)
    if payload.get("id", "").lower() != release_id.lower():
        raise mb.MusicBrainzError("Unexpected release ID in response")
    result = parse_release_media(payload, disc_id, track_count)
    # Official release genres are preferred. If unavailable, consult only the
    # exact release group's curated genres (not artist tags or free-form tags).
    # This is read-only metadata evidence, never an automatic approval.
    if not result["genres"]:
        group = payload.get("release-group") or {}
        group_id = group.get("id") if isinstance(group, dict) else None
        if isinstance(group_id, str) and RELEASE_ID.fullmatch(group_id):
            group_url = ("https://musicbrainz.org/ws/2/release-group/" +
                         urllib.parse.quote(group_id, safe="") + "?inc=genres&fmt=json")
            group_request = urllib.request.Request(group_url, headers={
                "User-Agent": mb._UA, "Accept": "application/json",
            })
            try:
                group_data = fetch(group_request, opener=opener, timeout=18, max_bytes=1_000_000)
                if group_data.get("id", "").lower() == group_id.lower():
                    result["genres"] = musicbrainz_genres(group_data)
                    if result["genres"]:
                        result["genre_source"] = "musicbrainz_release_group"
                else:
                    result["genre_lookup_incomplete"] = True
            except mb.MusicBrainzError:
                # Genre enrichment is optional; transient MusicBrainz 503/429
                # must not prevent accurate core rip/release identification.
                result["genre_lookup_incomplete"] = True
    return result


def cached_release_lookup():
    """Reuse provider responses within one serial scan or boxset preview."""
    from oscar.mb_client import fetch_json

    responses = {}

    def fetch(request, **options):
        url = request.full_url
        if url not in responses:
            payload = fetch_json(request, **options)
            if len(responses) >= 4:
                responses.pop(next(iter(responses)))
            responses[url] = payload
        return responses[url]

    def lookup(release_id, disc_id, track_count):
        return lookup_release_medium(release_id, disc_id, track_count, fetch=fetch)

    return lookup


def enrich_medium_works(result, *, fetch=None, opener=None, budget=32, persistent=True):
    """Opt-in bounded, rate-limited lookups for a selected medium only."""
    from oscar.mb_client import fetch_json
    from oscar import work_cache
    persistent = persistent and fetch is None and opener is None
    fetch = fetch or fetch_json
    cache = {}
    attempts = 0
    def lookup(identity):
        nonlocal attempts
        if not RELEASE_ID.fullmatch(identity):
            raise mb.MusicBrainzError("Invalid work MBID")
        if identity not in cache:
            saved = work_cache.get(identity) if persistent else None
            if saved is not None:
                cache[identity] = saved
                return saved
            if attempts >= budget:
                raise mb.MusicBrainzError("Work lookup budget exhausted")
            attempts += 1
            request = urllib.request.Request("https://musicbrainz.org/ws/2/work/" + identity + "?inc=work-rels&fmt=json",
                headers={"User-Agent": mb._UA, "Accept": "application/json"})
            payload = fetch(request, opener=opener, timeout=12, max_bytes=1_000_000)
            if not work_cache.valid(identity, payload):
                raise mb.MusicBrainzError("Incomplete work response")
            cache[identity] = payload
            if persistent:
                work_cache.put(identity, payload)
        return cache[identity]
    media = result.get("matched_media") or []
    if not media and result.get("total_media") == 1:
        media = result.get("all_media") or []
    if len(media) == 1:
        for track in media[0].get("tracks") or []:
            track["work_details"] = [enrich_work(w, lookup) for w in track.get("work_details") or []]
        media[0]["work_groups"] = group_tracks(media[0]["tracks"])
    return result
