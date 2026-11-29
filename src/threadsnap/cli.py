"""`tdp` command line. JSON on stdout, logs on stderr."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from functools import partial
from typing import Any

from threadsnap.core.models import SCHEMA_VERSION
from threadsnap.storage.fs import FileStore
from threadsnap.sync import KINDS, MODES, new_run_id, sync_user

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_SUSPICIOUS, EXIT_BLOCKED, EXIT_DRIFT = 0, 1, 2, 3, 4, 5


def _username(v: str) -> str:
    from threadsnap.providers.public_web.browser import validate_username

    try:
        return validate_username(v)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _dump(o: Any) -> Any:
    return o.model_dump(mode="json") if hasattr(o, "model_dump") else o


def emit(payload: dict[str, Any], items_key: str | None, json_lines: bool) -> None:
    if json_lines and items_key:
        for it in payload[items_key]:
            print(json.dumps(_dump(it), ensure_ascii=False))
        meta = {k: v for k, v in payload.items() if k != items_key}
        print(json.dumps({"_meta": meta}, ensure_ascii=False, default=_dump), file=sys.stderr)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=_dump))


PROVIDERS = ("public_web", "graphql_web")


def _provider(args, run_id: str):
    writer = None
    if getattr(args, "data_dir", None):
        store = FileStore(args.data_dir)
        writer = lambda kind, slug, payload: store.write_raw(run_id, kind, slug, payload)  # noqa: E731
    if getattr(args, "provider", "public_web") == "graphql_web":
        from threadsnap.providers.graphql_web.provider import LoggedOutGraphQLProvider

        return LoggedOutGraphQLProvider(raw_writer=writer, min_interval=args.min_interval,
                                        ops_cache=args.ops_cache, max_requests=args.max_requests)
    from threadsnap.providers.public_web.browser import PublicWebBrowserProvider

    return PublicWebBrowserProvider(raw_writer=writer, min_interval=args.min_interval)


def _http(provider) -> int | None:
    return provider.fetch_log[-1]["status"] if provider.fetch_log else None


def cmd_profile(args) -> int:
    t0 = time.monotonic()
    with _provider(args, new_run_id()) as prov:
        prof = prov.get_profile(args.username)
        emit({"schema_version": SCHEMA_VERSION, "profile": _dump(prof), "http_status": _http(prov),
              "elapsed_seconds": round(time.monotonic() - t0, 2)}, None, False)
    return EXIT_OK


def _list_cmd(args, method: str) -> int:
    t0 = time.monotonic()
    with _provider(args, new_run_id()) as prov:
        res = getattr(prov, method)(args.username, args.cursor) if args.cursor else getattr(prov, method)(args.username)
        payload = {"schema_version": SCHEMA_VERSION, "provider": prov.name, "username": args.username,
                   "count": len(res.items), "items": [_dump(i) for i in res.items],
                   "completeness": res.completeness.model_dump(), "has_more": res.has_more,
                   "next_cursor": res.next_cursor, "http_status": res.http_status, "raw_ref": res.raw_ref,
                   "elapsed_seconds": round(time.monotonic() - t0, 2)}
    emit(payload, "items", args.json_lines)
    return EXIT_OK


def cmd_posts(args) -> int:
    return _list_cmd(args, "get_user_posts")


def cmd_replies(args) -> int:
    return _list_cmd(args, "get_user_authored_replies")


def cmd_post(args) -> int:
    from threadsnap.providers.public_web.browser import normalize_post_ref

    if args.provider != "public_web":
        print("error: `post` is only supported by --provider public_web", file=sys.stderr)
        return EXIT_USAGE
    try:
        normalize_post_ref(args.ref)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    t0 = time.monotonic()
    with _provider(args, new_run_id()) as prov:
        post, replies = prov.get_post_with_replies(args.ref)
        payload = {"schema_version": SCHEMA_VERSION, "post": _dump(post), "replies": [_dump(r) for r in replies.items],
                   "replies_count": len(replies.items), "completeness": replies.completeness.model_dump(),
                   "http_status": replies.http_status, "elapsed_seconds": round(time.monotonic() - t0, 2)}
    emit(payload, None, False)
    return EXIT_OK if post else EXIT_ERROR


def cmd_sync(args) -> int:
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
    bad = [k for k in kinds if k not in KINDS]
    if bad:
        print(f"unknown kinds: {bad}; choose from {list(KINDS)}", file=sys.stderr)
        return EXIT_USAGE
    run_id = new_run_id()
    store = FileStore(args.data_dir)
    t0 = time.monotonic()
    with _provider(args, run_id) as prov:
        report = sync_user(prov, store, args.username, kinds, mode=args.mode, max_pages=args.max_pages)
    report.update(run_id=run_id, elapsed_seconds=round(time.monotonic() - t0, 2), data_dir=str(args.data_dir))
    emit(report, None, False)
    return EXIT_SUSPICIOUS if report["suspicious"] else EXIT_OK


def cmd_import(args) -> int:
    from threadsnap.providers.import_har import PROVIDER, ImportProvider

    run_id = new_run_id()
    store = FileStore(args.data_dir)
    prov = ImportProvider(args.file, args.source_username, raw_writer=lambda k, s, p: store.write_raw(run_id, k, s, p))
    res = prov.result
    up = store.upsert_posts(res.posts)
    cu = store.upsert_reply_contexts(res.reply_contexts, changed_post_ids={p.id for p in up.delta})
    report = {"schema_version": SCHEMA_VERSION, "provider": PROVIDER, "run_id": run_id,
              "source_username": args.source_username, "entries_seen": prov.bundle.entries_seen,
              "entries_used": prov.bundle.entries_used, "posts_parsed": len(res.posts),
              "reply_contexts_parsed": len(res.reply_contexts), "posts": up.summary(),
              "reply_contexts": cu.summary(), "raw_ref": prov.raw_ref,
              "delta": {"posts": [_dump(p) for p in up.delta], "reply_contexts": [_dump(c) for c in cu.delta]}}
    emit(report, None, False)
    return EXIT_OK if res.posts else EXIT_ERROR















def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="threadsnap", description="Collect public Threads posts and replies")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, data_dir=False, required_dir=False, jl=False):
        p.add_argument("--min-interval", type=float, default=3.0, help="seconds between requests (floor 3)")
        p.add_argument("--provider", choices=PROVIDERS, default="public_web",
                       help="public_web: anonymous page, first screen only; graphql_web: logged-out GraphQL, paginated")
        p.add_argument("--ops-cache", default=".cache/graphql_ops.json",
                       help="graphql_web: where harvested doc_ids are cached")
        p.add_argument("--max-requests", type=int, default=400, help="graphql_web: request budget per run")
        if data_dir:
            p.add_argument("--data-dir", required=required_dir, default=None,
                           help="data directory (raw captures%s)" % ("" if required_dir else " saved only if set"))
        if jl:
            p.add_argument("--json-lines", action="store_true", help="one JSON item per line on stdout")

    p = sub.add_parser("profile"); p.add_argument("username", type=_username); common(p, True); p.set_defaults(fn=cmd_profile)
    p = sub.add_parser("posts"); p.add_argument("username", type=_username); common(p, True, jl=True)
    p.add_argument("--cursor", help="graphql_web: next_cursor from a previous page"); p.set_defaults(fn=cmd_posts)
    p = sub.add_parser("replies", help="replies AUTHORED by USER, with parent context")
    p.add_argument("username", type=_username); common(p, True, jl=True)
    p.add_argument("--cursor", help="graphql_web: next_cursor from a previous page"); p.set_defaults(fn=cmd_replies)
    p = sub.add_parser("post"); p.add_argument("ref", metavar="URL_OR_CODE"); common(p, True); p.set_defaults(fn=cmd_post)
    p = sub.add_parser("sync"); p.add_argument("username", type=_username); p.add_argument("--kinds", default="posts,replies")
    p.add_argument("--mode", choices=MODES, default="incremental",
                   help="incremental: newest pages until caught up; backfill: whole history, resumable")
    p.add_argument("--max-pages", type=int, default=20, help="page budget per kind per run")
    common(p, True, True); p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("import", help="import a user-exported HAR or JSON file")
    p.add_argument("file"); p.add_argument("--source-username", required=True, type=_username)
    p.add_argument("--data-dir", default="data"); p.set_defaults(fn=cmd_import)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        return args.fn(args)
    except Exception as e:  # noqa: BLE001
        from threadsnap.providers.public_web.browser import BlockedError

        if isinstance(e, BlockedError):
            print(f"BLOCKED: {e}", file=sys.stderr)
            return EXIT_BLOCKED
        from threadsnap.core.provider import SchemaDriftError

        if isinstance(e, SchemaDriftError):
            print(f"SCHEMA DRIFT: {e}", file=sys.stderr)
            return EXIT_DRIFT
        logging.getLogger("threadsnap").exception("failed")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
