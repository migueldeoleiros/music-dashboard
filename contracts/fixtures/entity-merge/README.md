# entity-merge fixtures (M0)

Each `*.json` = `{"note"?, "status": <http status>, "headers": {...}, "body": <JSON body>}` for one response of
`contracts/entity-merge.md` (§4, §11.6, §12.5.8). All carry `Cache-Control: no-store`. Keys: source
`name:daft punk`, target/root `056e4f3e-d505-4dad-8ec1-d04f521cbb56`. `preview_token` values are placeholders.
Pagination-changed 409 keeps the existing body code `invalid_request` (HTTPException handler); clients key on status 409.
Generation string format `ingestion:enrichment:identity`; `mapping_version` = identity generation as string.

`artist_not_found.json` is the 404 of the artist-history GET routes: it keeps the existing `ErrorResponse` shape (code `invalid_request`, history contract §errors). The merge routes' `artist_not_found` code is `error_artist_not_found.json`.
