# threadsnap

Collect **public** Threads posts and replies of an account through the logged-out web app, the way a
browser sees them — with page budgets, rate limiting, incremental sync, and loud failures when Threads
blocks you or changes its schema.

> Not affiliated with, endorsed by, or sponsored by Meta. "Threads" is a trademark of Meta Platforms, Inc.
> Collect only public data, respect the site's terms and rate limits, and do not use this to bypass
> blocks or login walls: threadsnap stops on a block by design.

## Install

```bash
uv add "threadsnap @ git+https://github.com/poterpan/threadsnap@v0.1.0"
uv run playwright install chromium
```

## Use

```bash
# one-off reads (JSON on stdout)
threadsnap profile some_user
threadsnap posts some_user --provider graphql_web
threadsnap post https://www.threads.com/@some_user/post/CODE

# keep a local store up to date (incremental: newest pages until caught up; backfill: whole history, resumable)
threadsnap sync some_user --provider graphql_web --data-dir data --mode incremental --max-pages 40

# import a HAR / JSON file you exported from your own browser (secrets are never stored)
threadsnap import export.har --source-username some_user --data-dir data
```

Providers:

| provider | how | notes |
|---|---|---|
| `public_web` | renders the public profile in Chromium and parses the embedded data | first pages only |
| `graphql_web` | the web app's own logged-out GraphQL calls, made from a real browser page | paginates; refreshes query ids (doc_id) when they rotate |
| `import_har` | a file you exported | offline |

## Exit codes (for schedulers)

| code | meaning |
|---|---|
| 0 | ok |
| 3 | suspicious: zero items where the last run had data (nothing is overwritten) |
| 4 | blocked (HTTP 401 / 403 / 429): stops at once, retry later |
| 5 | schema drift: the web app changed even after refreshing query ids |

## Data layout (`--data-dir`)

`raw/` (gzip responses per run), `normalized/posts.jsonl` and `reply_contexts.jsonl` (one record per post,
content-hashed), `checkpoints/` (resume points per account and kind). Writes are atomic.

## Develop

```bash
uv sync && uv run pytest          # offline tests (fixtures)
THREADSNAP_LIVE_USER=some_public_account uv run pytest -m live   # hits threads.com with a real browser
```

## License

MIT
