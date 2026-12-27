"""Deterministic, offline VOD compiler. No scraping, stream requests, or URL discovery."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, unquote

ROOT = Path(__file__).resolve().parent
VERSION = "0.1.0"
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,79}\Z")
CATEGORIES = (
    "new", "movies", "series", "cartoons", "animated-series", "russian", "soviet",
    "documentary", "science", "travel", "humor", "shows", "cooking", "home",
    "nature", "family", "kids", "movies4k",
)
LABELS = dict(zip(CATEGORIES, (
    "Новинки", "Фильмы", "Сериалы", "Мультфильмы", "Мультсериалы",
    "Российское кино", "Советское кино", "Документальные", "Наука и технологии",
    "Путешествия", "Юмор", "Телешоу", "Кулинарные", "Строительство и ремонт",
    "Живая природа", "Семейный просмотр", "Детям", "4K",
)))
KINDS = {"movie": "movies", "series": "series", "cartoon": "cartoons",
         "animated-series": "animated-series", "show": "shows", "documentary": "documentary"}
SERIAL = {"series", "animated-series", "show"}
LICENSES = {f"https://creativecommons.org/licenses/{kind}/{ver}/"
            for kind in ("by", "by-sa") for ver in ("2.5", "3.0", "4.0")}
LICENSES.add("https://creativecommons.org/publicdomain/zero/1.0/")
TECHNICAL_FAILURES = {"timeout", "io", "unavailable", "decoder", "stall"}
LIMIT = 4 * 1024 * 1024


def require(check, message):
    if not check:
        raise ValueError(message)


def obj(value, name):
    require(isinstance(value, dict), name + ": object required")
    return value


def array(value, name):
    require(isinstance(value, list), name + ": array required")
    return value


def text(value, name, maximum=1024):
    require(isinstance(value, str) and 0 < len(value) <= maximum and
            value == value.strip() and not any(ord(c) < 32 or ord(c) == 127 for c in value),
            name + ": invalid text")
    return value


def ident(value, name):
    require(isinstance(value, str) and ID.fullmatch(value), name + ": invalid ID")
    return value


def integer(value, name, lo, hi):
    require(type(value) is int and lo <= value <= hi, name + ": invalid integer")
    return value


def exact_url(url, hosts, name):
    url = text(url, name, 2000)
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    require(parsed.scheme == "https" and parsed.hostname in hosts and
            parsed.netloc == parsed.hostname and not parsed.query and not parsed.fragment and
            path.startswith("/") and "\\" not in path and not any(ord(c) < 32 or ord(c) == 127 for c in path) and
            not any(segment in (".", "..") for segment in path.split("/")) and
            not any(c.isspace() for c in url), name + ": non-public or unapproved URL")
    return url


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def read_json(path):
    with path.open("rb") as fp:
        data = fp.read(LIMIT + 1)
    require(len(data) <= LIMIT, "input exceeds limit")
    def unique(pairs):
        out = {}
        for k, v in pairs:
            require(k not in out, "duplicate JSON key")
            out[k] = v
        return out
    return json.loads(data, object_pairs_hook=unique)


def commons_file_matches(url, evidence, name):
    # Commons uses the public, documented filename hash directory convention.
    # This establishes identity with the reviewed file, not HTTP availability.
    from urllib.parse import quote
    ep = urlsplit(evidence)
    require(ep.hostname == "commons.wikimedia.org" and ep.path.startswith("/wiki/File:"),
            "Commons file evidence required")
    filename = unquote(ep.path.removeprefix("/wiki/File:"))
    require(filename and "/" not in filename and "\\" not in filename, "invalid Commons filename")
    h = hashlib.md5(filename.encode("utf-8")).hexdigest()
    escaped = quote(filename, safe="()._-")
    prefix = "https://upload.wikimedia.org/wikipedia/commons/"
    original = prefix + h[0] + "/" + h[:2] + "/" + escaped
    transcoded = prefix + "transcoded/" + h[0] + "/" + h[:2] + "/" + escaped + "/" + escaped
    require(url == original or (url.startswith(transcoded + ".") and
            re.fullmatch(r"\.([0-9]{2,4})p\.vp9\.webm", url[len(transcoded):])),
            name + ": URL does not correspond to reviewed Commons file")


def revoked_ids(registry):
    explicit = set(array(registry.get("revoked_source_ids", []), "revocations"))
    providers = obj(registry["providers"], "providers")
    known = {r["id"] for r in array(registry["approved_sources"], "approved_sources")}
    require(all(ident(s, "revocation") in known for s in explicit), "unknown revocation")
    # A revoked provider is excluded from all current publications.
    return explicit | {r["id"] for r in registry["approved_sources"]
                       if providers[r["provider"]].get("status") == "revoked"}


def admission_index(registry):
    registry = obj(registry, "registry")
    providers = obj(registry["providers"], "providers")
    revoked = revoked_ids(registry)
    approvals = {}
    seen = set()
    endpoint_owners = {}
    for raw in array(registry["approved_sources"], "approved_sources"):
        row = obj(raw, "approved source")
        sid = ident(row["id"], "source")
        require(sid not in seen, "duplicate source")
        seen.add(sid)
        if sid in revoked:
            continue
        provider = ident(row["provider"], "provider")
        policy = obj(providers[provider], "provider")
        require(policy.get("status") == "approved", "provider not approved")
        mode = row["mode"]
        require(mode in ("native", "page"), "unsupported playback mode")
        hosts = array(policy[mode + "_hosts"], "hosts")
        url = exact_url(row["url"], hosts, "source URL")
        require(url not in endpoint_owners, "endpoint reused across approvals")
        endpoint_owners[url] = sid
        work = ident(row["work_id"], "source work")
        unit = ident(row["unit_id"], "source unit")
        edition = ident(row["edition_id"], "source edition")
        rights = obj(row["rights"], "rights")
        require(rights["license"] in LICENSES, "license not admitted")
        evidence = exact_url(rights["evidence"], array(policy["evidence_hosts"], "evidence hosts"), "rights evidence")
        credit = text(rights["credit"], "credit", 300)
        require(rights.get("territory") == "global-open-license", "territory not admitted")
        reviewed = text(rights["reviewed_on"], "review date", 10)
        require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", reviewed), "invalid review date")
        require(row.get("availability") == "NOT_RUN", "compiler cannot attest playback")
        priority = integer(row["priority"], "priority", 0, 9999)
        language = row.get("audio_language")
        require(language is None or re.fullmatch(r"[a-z]{2,3}(?:-[A-Z]{2})?", language), "invalid language")
        result = dict(id=sid, provider=provider, mode=mode, url=url,
                      work_id=work, unit_id=unit, edition_id=edition, priority=priority,
                      availability="NOT_RUN", audio_language=language,
                      rights=dict(license=rights["license"], evidence=evidence,
                                  credit=credit, territory=rights["territory"], reviewed_on=reviewed))
        if mode == "native":
            if provider == "wikimedia-commons":
                commons_file_matches(url, evidence, sid)
            mime = row["mime"]
            suffix = urlsplit(url).path.lower()
            require((mime == "video/webm" and suffix.endswith(".webm")) or
                    (mime == "video/mp4" and suffix.endswith(".mp4")) or
                    (mime == "application/x-mpegURL" and suffix.endswith(".m3u8")),
                    "format not admitted")
            result["mime"] = mime
            if row.get("profile_label"):
                result["profile_label"] = text(row["profile_label"], "profile", 50)
            # No 4K inference from a file name or declared profile.
            result["verified_width"] = None
            result["verified_height"] = None
        approvals[sid] = result
    return approvals


def canonical_catalog(records, registry):
    approvals = admission_index(registry)
    revoked = revoked_ids(registry)
    works, units, bound, work_ids = {}, {}, set(), set()
    for row in array(records["works"], "works"):
        wid = ident(row["id"], "work ID")
        require(wid not in work_ids, "duplicate work")
        work_ids.add(wid)
        kind = row["kind"]
        require(kind in KINDS, "invalid kind")
        year = row.get("year")
        if year is not None:
            integer(year, "year", 1880, 2100)
        tags = array(row.get("categories", []), "categories")
        require(all(t in CATEGORIES and t != "movies4k" for t in tags), "unknown or unverified category")
        categories = sorted(set([KINDS[kind]] + tags), key=CATEGORIES.index)
        work = dict(id=wid, title=text(row["title"], "title", 250),
                    original_title=text(row["original_title"], "original title", 250),
                    kind=kind, year=year, categories=categories, units=[])
        if row.get("description"):
            work["description"] = text(row["description"], "description", 1000)
        if row.get("metadata_evidence"):
            work["metadata_evidence"] = exact_url(row["metadata_evidence"],
                ["commons.wikimedia.org", "studio.blender.org"], "metadata evidence")
        # Omit artwork unless independently reviewed artwork data is introduced.
        for raw in array(row["units"], "units"):
            uid = ident(raw["id"], "unit ID")
            require(uid not in units, "duplicate unit")
            edition = ident(raw["edition_id"], "edition ID")
            episode = raw.get("episode")
            season = raw.get("season")
            if kind in SERIAL:
                integer(episode, "episode", 1, 100000)
                if season is not None:
                    integer(season, "season", 0, 10000)
            else:
                require(episode is None and season is None, "movie cannot have episode")
            require(not any(u["season"] == season and u["episode"] == episode and
                            u["edition_id"] == edition for u in work["units"]), "duplicate episode/edition")
            ref_ids = array(raw["source_ids"], "source references")
            require(ref_ids, "empty unit")
            sources = []
            for sid in ref_ids:
                ident(sid, "source reference")
                if sid in revoked:
                    continue
                require(sid in approvals and sid not in bound, "unapproved/duplicate source reference")
                source = approvals[sid]
                require((source["work_id"], source["unit_id"], source["edition_id"]) ==
                        (wid, uid, edition), "source identity mismatch")
                bound.add(sid)
                sources.append({k: v for k, v in source.items() if k not in ("work_id", "unit_id", "edition_id")})
            if not sources:
                continue  # explicitly revoked; do not keep a stale playable card
            sources.sort(key=lambda s: (s["mode"] != "native", s["priority"], s["id"]))
            unit = dict(id=uid, edition_id=edition, title=text(raw["title"], "unit title", 250),
                        season=season, episode=episode, sources=sources)
            if raw.get("duration_seconds") is not None:
                unit["duration_seconds"] = integer(raw["duration_seconds"], "duration", 1, 86400)
            work["units"].append(unit)
            units[uid] = unit
        if not work["units"]:
            require(revoked, "work has no approved units")
            continue
        work["units"].sort(key=lambda x: (x["season"] or 0, x["episode"] or 0, x["id"]))
        works[wid] = work
    require(works or revoked, "empty catalog: keep previous generation")
    require(bound == set(approvals), "unused approval: review registry/manifest")
    return dict(schema_version=1, index_version=VERSION,
                categories=[dict(id=k, label=LABELS[k]) for k in CATEGORIES],
                works=sorted(works.values(), key=lambda w: w["id"]))


def fallback(unit, failed_id, reason):
    """Only equivalent authorized native sources and technical errors; not policy denial."""
    if reason not in TECHNICAL_FAILURES:
        return []
    leader = next((s for s in unit["sources"] if s["id"] == failed_id and s["mode"] == "native"), None)
    if leader is None:
        return []
    # Unknown language cannot establish equivalence across providers.
    return [s["id"] for s in unit["sources"] if s["id"] != failed_id and
            s["mode"] == "native" and
            (s["provider"] == leader["provider"] and s["audio_language"] == leader["audio_language"]
             or leader["audio_language"] is not None and s["audio_language"] == leader["audio_language"])]


def attr(value):
    return str(value).replace('"', "’")


def m3u(catalog, category=None):
    lines = ["#EXTM3U"]
    for work in catalog["works"]:
        if category is not None and category not in work["categories"]:
            continue
        for unit in work["units"]:
            native = next((s for s in unit["sources"] if s["mode"] == "native"), None)
            if native is None:
                continue
            attrs = {"tvg-id": unit["id"], "tvg-name": unit["title"],
                     "tvg-type": "series" if work["kind"] in SERIAL else "movie",
                     "group-title": LABELS[category or KINDS[work["kind"]]],
                     "x-work-id": work["id"], "x-edition-id": unit["edition_id"],
                     "x-licence": native["rights"]["license"], "x-credit": native["rights"]["credit"],
                     "x-evidence": native["rights"]["evidence"], "x-availability": native["availability"]}
            if work["year"] is not None:
                attrs["year"] = work["year"]
            if work["kind"] in SERIAL:
                attrs["series-name"] = work["title"]
                if unit["season"] is not None:
                    attrs["season"] = unit["season"]
                attrs["episode"] = unit["episode"]
            fields = " ".join(f'{k}="{attr(v)}"' for k, v in attrs.items())
            lines.extend([f'#EXTINF:{unit.get("duration_seconds", -1)} {fields},{unit["title"]}', native["url"]])
    return ("\n".join(lines) + "\n").encode("utf-8")


def outputs(catalog):
    units = [u for w in catalog["works"] for u in w["units"]]
    sources = [s for u in units for s in u["sources"]]
    native = sum(s["mode"] == "native" for s in sources)
    status = dict(schema_version=1, index_version=VERSION, work_count=len(catalog["works"]),
                  unit_count=len(units), native_source_count=native, page_source_count=len(sources)-native,
                  playback_test="NOT_RUN", network_refresh="NOT_IMPLEMENTED",
                  category_counts={k: sum(k in w["categories"] for w in catalog["works"]) for k in CATEGORIES})
    result = {"vod.json": encoded(catalog), "all.m3u": m3u(catalog), "status.json": encoded(status)}
    for category in CATEGORIES:
        result[category + ".m3u"] = m3u(catalog, category)
    return result


def publish(files, base):
    """Immutable generation, atomic pointer; never overwrite a prior good snapshot."""
    hashes = {name: sha(data) for name, data in sorted(files.items())}
    generation = sha(encoded(hashes))
    snapshots = base / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    destination = snapshots / generation
    if destination.exists():
        require(destination.is_dir() and all((destination/name).is_file() and
                sha((destination/name).read_bytes()) == digest for name, digest in hashes.items()),
                "existing generation integrity failure")
    else:
        with tempfile.TemporaryDirectory(dir=snapshots, prefix=".stage-") as tmp:
            stage = Path(tmp)/"generation"
            stage.mkdir()
            for name,data in files.items():
                (stage/name).write_bytes(data)
            os.replace(stage, destination)
    pointer = encoded(dict(schema_version=1, generation=generation, base=f"snapshots/{generation}/", files=hashes))
    with tempfile.NamedTemporaryFile(dir=base, prefix=".pointer-", delete=False) as tmp:
        tmp.write(pointer)
        tmp.flush()
        os.fsync(tmp.fileno())
        path = Path(tmp.name)
    try:
        os.replace(path, base/"current.json")
    finally:
        path.unlink(missing_ok=True)
    return generation


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--records", type=Path, default=ROOT/"records.json")
    cli.add_argument("--registry", type=Path, default=ROOT/"registry.json")
    cli.add_argument("--out", type=Path, default=Path("out/vod-index"))
    args = cli.parse_args()
    catalog = canonical_catalog(read_json(args.records), read_json(args.registry))
    files = outputs(catalog)
    generation = publish(files, args.out)
    print(json.dumps(dict(generation=generation, **json.loads(files["status.json"])), ensure_ascii=False))


if __name__ == "__main__":
    main()
