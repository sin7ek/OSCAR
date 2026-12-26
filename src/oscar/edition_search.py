"""Cross-reference physical identifiers without accepting a release."""
import re
import unicodedata
import urllib.parse
import urllib.request

from oscar import discogs_readonly, edition_provenance, musicbrainz, ripping
from oscar.boxsets import RELEASE_ID
from oscar.mb_client import fetch_json
from oscar.physical_release import _normalized_catalog
from oscar.pressing_evidence import observed_matrix


def _digits(value):
    return re.sub(r"[^0-9]", "", str(value or ""))


def _name_key(value):
    normalized = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(char for char in normalized if char.isalnum())


def shares_release_identifiers(artist, title, barcode, labels, candidate):
    catalogs = {_normalized_catalog(value) for value in candidate.get("catalog_numbers", [])} - {""}
    return (
        bool(_name_key(artist) and _name_key(title) and _digits(barcode))
        and _digits(barcode) in {_digits(value) for value in candidate.get("barcodes", [])}
        and any(_normalized_catalog(label.get("catalog_number")) in catalogs for label in labels)
        and _name_key(title) == _name_key(candidate.get("title"))
        and _name_key(artist) == _name_key(candidate.get("artist"))
    )


def _discogs_links(ids):
    if not ids:
        return {}
    urls = {f"https://www.discogs.com/release/{n}": n for n in ids}
    params = [("inc", "release-rels"), ("fmt", "json")]
    params += [("resource", url) for url in urls]
    request = urllib.request.Request(
        "https://musicbrainz.org/ws/2/url?" + urllib.parse.urlencode(params),
        headers={"User-Agent": musicbrainz._UA, "Accept": "application/json"},
    )
    data = fetch_json(request, timeout=12, max_bytes=500_000, allow_404=True) or {}
    result = {}
    for item in data.get("urls", [data]):
        discogs_id = urls.get(item.get("resource"))
        if not discogs_id:
            continue
        for relation in item.get("relations", []):
            release = relation.get("release") or {}
            if RELEASE_ID.fullmatch(str(release.get("id") or "")):
                result.setdefault(release["id"], set()).add(discogs_id)
    return result


def _discogs_candidates(catalog, barcode, matrix, mastering_sid, mould_sid, discogs_release):
    return discogs_readonly.search_pressings(
        catalog=catalog, barcode=barcode, matrix=matrix,
        mastering_sid=mastering_sid, mould_sid=mould_sid,
        discogs_release=discogs_release, expanded=True,
    )


def _musicbrainz_identifier(observed, documented, normalize):
    documented = [value for value in dict.fromkeys(documented) if normalize(value)]
    if not observed:
        status = "not_entered"
    elif observed in documented:
        status = "exact"
    elif any(normalize(observed) == normalize(value) for value in documented):
        status = "normalized"
    else:
        status = "differs" if documented else "not_documented"
    return {"status": status, "observed": observed, "documented": documented[:5]}


_MIN_SUGGESTION_SCORE = 5


def _explain_ranking(ranked):
    if not ranked:
        return None, "No MusicBrainz CD candidates matched the search."
    top = ranked[0]
    top_score = top["score"]
    tied = sum(row["score"] == top_score for row in ranked)
    if top.get("barcode_conflict"):
        suggested = None
        summary = "The highest-ranked candidate has a barcode conflict. Review the candidates manually."
    elif top_score < _MIN_SUGGESTION_SCORE:
        suggested = None
        summary = f"No suggestion. The highest score is {top_score} and {_MIN_SUGGESTION_SCORE} points are needed."
    elif tied > 1:
        suggested = None
        summary = f"No suggestion. {tied} candidates tie for first place with {top_score} points."
    else:
        suggested = top["id"]
        summary = f"One candidate leads with {top_score} points. Confirm the physical pressing separately."
    rank = 0
    last_score = None
    for position, row in enumerate(ranked, 1):
        if row["score"] != last_score:
            rank = position
            last_score = row["score"]
        if row.get("barcode_conflict"):
            decision = "Barcode conflict excludes this candidate from suggestion."
        elif rank > 1:
            decision = f"The highest-ranked candidate scored {top_score} points."
        elif suggested == row["id"]:
            decision = "Suggested for review as the unique highest-scoring candidate."
        else:
            decision = summary
        row["ranking"].update(rank=rank, decision=decision)
    return suggested, summary


def _variant_matches(matrix, variant):
    comparison = variant["comparison"]
    return (bool(matrix) and comparison.get("Matrix / Runout") == "matches"
            and variant["variant"] != "Unnumbered identifiers"
            and all(value == "matches" for value in comparison.values()))


def search(job_id, *, catalog, barcode, matrix, mastering_sid, mould_sid, discogs_release=""):
    if not musicbrainz.lookup_enabled():
        raise ValueError("MusicBrainz lookup is disabled")
    rip = ripping.status(job_id)
    if rip.get("status") != "needs_verification":
        raise ValueError("Select a completed full-disc rip")
    catalog, matrix, mastering_sid, mould_sid = map(
        observed_matrix, (catalog, matrix, mastering_sid, mould_sid))
    barcode = re.sub(r"[ -]", "", barcode or "")
    if barcode and not re.fullmatch(r"[0-9]{8,14}", barcode):
        raise ValueError("Enter the full printed barcode")
    pinned = discogs_readonly.pressing_release_id(discogs_release)
    if not any((catalog, barcode, matrix, pinned)):
        raise ValueError("Enter a catalog number, barcode, matrix or Discogs release")
    from oscar.go_controller import _source_plan
    plan = _source_plan(job_id)
    if plan.get("disc_id") != rip.get("disc_id"):
        raise ValueError("Saved disc identity differs from extraction")
    candidates = {}
    notices = []

    def add(releases, source):
        for release in releases:
            release_id = release.get("id")
            if not isinstance(release_id, str) or not RELEASE_ID.fullmatch(release_id):
                continue
            row = candidates.setdefault(release_id, {"id": release_id, "sources": set()})
            row["sources"].add(source)
            for field in ("title", "artist", "labels", "barcode", "country", "date", "formats", "annotation", "discogs_release_ids"):
                if release.get(field):
                    row[field] = release[field]

    saved = edition_provenance.saved_disc_candidates(job_id, plan["disc_id"])
    if saved is not None:
        add(saved, "disc_lookup")
    else:
        try:
            add(musicbrainz.lookup_releases(plan["disc_id"], plan["toc_string"])["releases"], "disc_lookup")
        except musicbrainz.MusicBrainzError as exc:
            notices.append("MusicBrainz disc lookup: " + str(exc))
    for field, value in (("barcode", barcode), ("catalog_number", catalog), ("matrix_runout", matrix)):
        if value:
            try:
                add(musicbrainz.search_release_candidates(**{field: value})["releases"], field)
            except musicbrainz.MusicBrainzError as exc:
                notices.append(f"MusicBrainz {field}: {exc}")
    discogs = []
    links = {}
    discogs_status = "needs_identifiers"
    if catalog or barcode or pinned:
        if discogs_readonly.configured():
            discogs_status = "unavailable"
            try:
                found = _discogs_candidates(catalog, barcode, matrix, mastering_sid, mould_sid,
                                            discogs_release)
                discogs = found["releases"]
                if discogs or not found.get("errors"):
                    discogs_status = "searched"
                notices.extend(found.get("errors", []))
                if found.get("truncated"):
                    notices.append("Discogs results were limited to 20 inspected releases. "
                                   "Enter a known Discogs release ID or URL to include it directly.")
                # First retain forward URL relations returned with the Disc ID. A
                # later provider failure must not discard that evidence.
                for row in candidates.values():
                    if row.get("discogs_release_ids"):
                        links[row["id"]] = set(row["discogs_release_ids"])
                unresolved = {item["id"] for item in discogs} - {
                    discogs_id for ids in links.values() for discogs_id in ids
                }
                reverse = _discogs_links(sorted(unresolved))
                for release_id, ids in reverse.items():
                    links.setdefault(release_id, set()).update(ids)
            except (discogs_readonly.DiscogsError, musicbrainz.MusicBrainzError) as exc:
                notices.append("Discogs cross-reference: " + str(exc))
        else:
            discogs_status = "unconfigured"
            notices.append("Discogs lookup needs OSCAR_DISCOGS_PAT.")
    for release_id in links:
        add([{"id": release_id}], "linked_discogs_release")
    ranked = []
    for row in candidates.values():
        formats = row.get("formats", [])
        if formats and not any("CD" in item.upper() for item in formats):
            continue
        sources = row["sources"]
        labels = row.get("labels", [])
        catalog_detail = _musicbrainz_identifier(
            catalog, [item.get("catalog_number") for item in labels], _normalized_catalog)
        barcode_detail = _musicbrainz_identifier(barcode, [row.get("barcode")], _digits)
        cat_matches = catalog_detail["status"] in {"exact", "normalized"}
        barcode_matches = barcode_detail["status"] in {"exact", "normalized"}
        if barcode_detail["status"] == "differs":
            row["barcode_conflict"] = True
        references = []
        for item in discogs:
            linked = item["id"] in links.get(row["id"], ())
            shared = shares_release_identifiers(row.get("artist"), row.get("title"),
                                                row.get("barcode"), labels, item)
            if linked or shared:
                references.append({**item, "link": "MusicBrainz URL relation" if linked else
                                   "Shared artist, title, barcode and catalog number"})
        linked_pressing = any(
            item["link"] == "MusicBrainz URL relation" and _variant_matches(matrix, variant)
            for item in references for variant in item.get("variants", [])
        )
        variants = [variant for item in references for variant in item.get("variants", [])]
        telephone_like = bool(re.fullmatch(r"0\d{1,4}[ .-]\d{3,4}[ .-]\d{3,4}", matrix))
        supported = not telephone_like and any(_variant_matches(matrix, variant) for variant in variants)
        annotation = " ".join(row.pop("annotation", "").split())
        matrix_phrase = re.escape(" ".join(matrix.split()))
        annotation_match = matrix and not telephone_like and re.search(
            r"(?<!\w)" + matrix_phrase + r"(?!\w)", annotation, re.I)
        factors = [
            {"reason": reason, "points": points}
            for applies, reason, points in (
                (linked_pressing and not telephone_like,
                 "MusicBrainz directly links the Discogs release with the matching pressing", 5),
                (supported, "One numbered Discogs variant matches every entered pressing identifier", 8),
                (annotation_match, "MusicBrainz annotation contains the entered matrix", 6),
                (references, "Discogs and MusicBrainz release evidence linked", 3),
                (barcode_matches, "MusicBrainz barcode matches", 4),
                (cat_matches, "MusicBrainz catalog number matches", 3),
                ("disc_lookup" in sources, "Found by saved Disc ID/TOC lookup", 2),
                (row.get("barcode_conflict"), "MusicBrainz barcode conflicts", -15),
            ) if applies
        ]
        matrix_statuses = {
            variant.get("identifier_details", {}).get("Matrix / Runout", {}).get(
                "status", variant["comparison"].get("Matrix / Runout"))
            for variant in variants
        } - {None}
        notes = []
        if telephone_like:
            notes.append("A telephone-like matrix marking is not scored as pressing evidence.")
        elif matrix and not supported:
            if matrix_statuses & {"matches", "exact", "normalized"}:
                notes.append("The matrix matches a Discogs entry, but no numbered variant matches all entered identifiers.")
            elif "partial" in matrix_statuses:
                notes.append("Discogs shows a partial matrix match. No numbered variant confirms the full matrix.")
            elif "differs" in matrix_statuses:
                notes.append("The entered matrix differs from all documented matrices in the linked Discogs variants.")
            else:
                notes.append("No linked Discogs variant documents a matrix to compare.")
        if "matrix_runout" in sources and not annotation_match and not telephone_like:
            notes.append("Returned by MusicBrainz annotation search without an exact matrix phrase.")
        row.update({"discogs": references, "catalog_matches": cat_matches,
                    "barcode_matches": barcode_matches, "sources": sorted(sources),
                    "identifier_details": {"Catalog number": catalog_detail, "Barcode": barcode_detail},
                    "ranking": {"factors": factors, "notes": notes},
                    "score": sum(factor["points"] for factor in factors)})
        ranked.append(row)
    ranked.sort(key=lambda x: (-x["score"], x["id"]))
    recommended, ranking_summary = _explain_ranking(ranked)
    ranked = ranked[:12]
    try:
        edition_provenance.save(
            job_id, plan["disc_id"], "combined_search", ranked,
            identifiers={"catalog": catalog, "barcode": barcode, "matrix": matrix,
                         "mastering_sid": mastering_sid, "mould_sid": mould_sid,
                         "discogs_release": pinned},
            suggested=recommended, notices=notices, ranking_summary=ranking_summary,
        )
    except (ripping.RipError, OSError):
        notices.append("Edition search evidence could not be saved to the staging job.")
    return {"releases": ranked, "recommended": recommended, "notices": notices,
            "ranking_summary": ranking_summary,
            "discogs_status": discogs_status, "discogs_count": len(discogs),
            "unlinked_discogs": [item for item in discogs if not any(
                reference["id"] == item["id"]
                for release in ranked for reference in release["discogs"])]}
