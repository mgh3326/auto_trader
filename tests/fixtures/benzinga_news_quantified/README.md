# Benzinga NewsQuantified fixtures (hk 7188)

- `newsquantified_doc_example.json` is the documented `Response (200 OK)` JSON
  body, copied byte for byte from
  https://docs.benzinga.com/api-reference/newsquantified-api/get-newsquantified-data.md
  (read 2026-11-29). It is a documentation example, **not** a captured provider
  response. Its reaction fields are empty strings.

- `session_boundary_rows.json` is **synthetic**: rows in the documented shape
  with redacted ids, one at each side of the regular-session open and close on an
  EDT date (2026-10-30, 13:30-20:00 UTC) and an EST date (2026-11-06,
  14:30-21:00 UTC), plus one after-hours item past midnight UTC. `PUBt`/`RECt`
  follow the shape the design session observed (offset-less UTC, equal to each
  other). `Main` is the observed regular-session `NewsSess` value; the
  after-hours spelling is illustrative and nothing reads it.

Rows with filled reaction values in the tests are built from the documented
example and are synthetic.
