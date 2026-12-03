Goal: add a sibling machine-token latest-context read endpoint that gathers existing news, disclosure, market-event, and investor-flow reads for one symbol without adding collection or write paths.

Data shape: response contains `market`, normalized `symbol`, `read_at`, four independently closed parts (`ok`, `confirmed_none`, `not_confirmed`, `unsupported`), and aggregate `provider_calls`. Each part has `items`; flow items carry their existing source basis time, amount/quantity unit, and provisional state.

Acceptance:
1. New tests distinguish `confirmed_none` from `not_confirmed` for all four parts and prove auth refuses before reads.
2. Ruff passes for changed Python files.
3. New test file appears once in `ci_shards`.
4. Endpoint reuses existing paths and does not add a collector, schedule, or write path.

Playbook: feature — data shape, thinnest end-to-end endpoint, then status and auth edges.

Evidence: base worktree `wk/athk8247-nonprice-latest` at `8be758e145c753a479abce9dfc6e93750e5cb269`; hk decision item 3 directs this follow-on after `/latest`.

Verified unit 1: `uv run pytest tests/routers/test_research_latest_context.py -q` → `7 passed, 8 warnings in 3.59s`; external HTTP boundary `0 blocked requests`; socket guard `blocked_attempts=0 workers=0`. `uv run ruff check app/routers/research_latest_context.py app/schemas/research_latest_context.py app/main.py tests/routers/test_research_latest_context.py` → `All checks passed!`; `uv run ruff format --check ...` → `4 files already formatted`; `git diff --check` → clean. `ci_shards/shard-4.txt` contains the test path once.

Merged `origin/main` at `c231984de` with no conflicts, then reran on the merged tree: `uv run pytest tests/routers/test_research_latest_context.py -q` → `7 passed, 8 warnings in 3.99s`; boundary guards reported `0 blocked requests`, `blocked_attempts=0 workers=0`. Ruff check/format, `git diff --check`, and one-time shard registration passed again. The merge included unrelated main changes; none were resolved by editing their lines.
