# TELIK VOD Index 0.1.0 — Multi-Source Cinema Catalog

Isolated from the existing IPTV and `cinema/` jobs. Local/offline compiler and reviewed seed, not a remote discovery, availability checker or a released player.

## Run

```sh
python3 -m unittest vod.tests -v
python3 -m vod.build --out out/vod-index
```

The canonical JSON and all M3U projections are in the immutable generation addressed by `out/vod-index/current.json`: follow its `base` and verify the file SHA-256 values. `all.m3u` has one default native link per unit; fallback sources and rights evidence remain in `vod.json`. The compiler rejects mixed editions, duplicate source IDs, unapproved URLs, unsupported license types, tokens/query strings, and unreviewed 4K labels. It preserves the previous snapshot when an ordinary build fails. Revoked sources/providers are excluded before compilation; explicitly revoked-only catalogs may publish empty, rather than retaining revoked records. Distribute only the generation named by the current pointer; on public publication replace/purge older withdrawn artifacts as part of the release process.

## Model

- `records.json`: canonical work ID, kind, year, independently reviewed text, categories; units (film or episode), canonical edition and approved-source references.
- `registry.json`: manually reviewed exact source, provider, unit/edition binding, rights license/evidence/credit/territory, mode, priority and availability. `revoked_source_ids` (optional) and provider status `revoked` remove sources. Source URLs cannot grant their own approval. A Commons direct URL must correspond to the documented file-name MD5 path for the exact evidence page.
- `candidates.json`: audit-only list; never ingested. No automatic permission based on a listing, uploader claim, or project code license.
- `vod.json`: stable deduplicated cards and episode/edition source lists. Explicit `NOT_RUN` is not verification. A page source is not a native stream and is excluded from M3U. Fallback helper only returns equivalent native alternatives on technical failure, not access/geo/DRM denial; client integration and retry budgets are next steps.
- All 16 requested sections plus kids and 4K are category projections, not separate cards; 4K empty until measured/verified, no claimed audio tracks. Unknown season is null, not invented. No poster rights claim; no thumbnails downloaded; credits/rights preserved in JSON and extended M3U metadata.
- No outbound requests, media download, UA spoofing, signed URL regeneration, scripts, proxy, closed API or embed extraction. No entire external playlists imported. No secrets in public outputs.

Seed evidence: 3 previously approved CI18 works/profiles + 3 additional Commons files (Elephants Dream, Spring, Caminandes 3). New original URLs are derived from canonical file titles following [MediaWiki hashed upload path documentation](https://www.mediawiki.org/wiki/Manual:$wgHashedUploadDirectory); exact identity and open licenses were reviewed on the file pages linked in `registry.json`, but reachability and actual playback were not tested. Spring's official project page is a browser link only. All rights statements must be reviewed before external publication; no new streaming rights are inferred from a git repo.

## Release gate

The candidate workflow is **manual-only**; not activated, not scheduled, no publishing to IPTV, Dropbox or Pages. A future release needs separately approved ingest adapters for the audited sources and individual primary evidence, controlled metadata refresh, client support for current.json / verified digest and format-specific streams, on-device playback and attribution UI. Do not connect unverified sources or claim all seed URLs play. No modifications to existing `cinema.yml`, `cinema/`, IPTV or TELIK.
