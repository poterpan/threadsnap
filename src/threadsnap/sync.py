"""Provider-independent sync orchestration (fetch pages -> normalize -> upsert -> checkpoint).

Modes:
- ``incremental``: start at the newest page and follow cursors until a page reaches the
  checkpoint's ``newest_created_at`` (caught up), the provider runs out of pages, or
  ``max_pages`` is hit. A run stopped by ``max_pages`` before catching up does NOT advance the
  checkpoint date, so the next run re-reads from the top instead of silently skipping the
  uncollected middle.
- ``backfill``: walk the whole history. The cursor is saved after every page, so a run cut
  short by ``max_pages``, a timeout or a block resumes where it stopped. Once the end is
  reached the backfill is marked done and later backfill calls are no-ops.

Every page is upserted as soon as it arrives (atomic writes): an interrupted run keeps what it got.
Providers without pagination (public_web) return one page with no cursor.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from threadsnap.core.models import Post, utcnow_iso
from threadsnap.core.provider import BudgetExhausted, SchemaDriftError, ThreadsProvider
from threadsnap.storage.fs import FileStore

log = logging.getLogger("threadsnap.sync")

KINDS = ("posts", "replies")
MODES = ("incremental", "backfill")


def new_run_id() -> str:
    return utcnow_iso().replace(":", "").replace("-", "") + "-" + uuid.uuid4().hex[:6]


def _fetch(provider: ThreadsProvider, username: str, kind: str, cursor: str | None):
    """-> (result, posts to store, reply contexts, [(id, created_at)] of the user's own items)."""
    if kind == "posts":
        res = provider.get_user_posts(username, cursor)
        posts: list[Post] = [p for p in res.items if (p.author.username or "").lower() == username.lower()]
        return res, posts, [], [(p.id, p.created_at) for p in posts]
    res = provider.get_user_authored_replies(username, cursor)
    posts = [x for c in res.items for x in (c.reply, c.parent, c.root) if x is not None]
    return res, posts, list(res.items), [(c.reply.id, c.reply.created_at) for c in res.items]


def _add(total: dict[str, int], part: dict[str, int]) -> None:
    for k, v in part.items():
        total[k] = total.get(k, 0) + v


def sync_kind(provider: ThreadsProvider, store: FileStore, username: str, kind: str, *,
              mode: str, max_pages: int, report: dict[str, Any]) -> dict[str, Any]:
    cp = store.load_checkpoint(provider.name, username, kind) or {}
    newest_known = cp.get("newest_created_at")
    backfill = dict(cp.get("backfill") or {})
    if mode == "backfill" and backfill.get("done"):
        return {"mode": mode, "status": "ok", "note": "backfill already complete", "pages": 0, "fetched": 0}
    cursor = backfill.get("cursor") if mode == "backfill" else None
    started_from_top = cursor is None

    entry: dict[str, Any] = {"mode": mode, "pages": 0, "fetched": 0, "posts": {}, "stop": None, "oldest_seen": None}
    if kind == "replies":
        entry["reply_contexts"] = {}
    ids_dates: list[tuple[str, str | None]] = []
    res = None
    while True:
        try:
            res, posts, ctxs, own = _fetch(provider, username, kind, cursor)
        except BudgetExhausted:
            if res is None:
                raise
            entry["stop"] = "request_budget"
            break
        except SchemaDriftError:
            if mode == "backfill" and res is None and not started_from_top:
                # The saved cursor may simply have expired. Forget it so the next backfill restarts from
                # the top (already-stored items are deduped) instead of failing on it forever.
                backfill.update(cursor=None, restarts=int(backfill.get("restarts") or 0) + 1, updated_at=utcnow_iso())
                store.update_checkpoint_fields(provider.name, username, kind, backfill=backfill)
                log.error("%s/%s: resumed backfill cursor rejected; cleared, next backfill restarts from the top",
                          username, kind)
            raise
        entry["pages"] += 1
        if entry["pages"] == 1 and cursor is None and store.is_suspicious_zero(provider.name, username, kind, len(own)):
            entry.update(status="suspicious_zero", http_status=res.http_status,
                         note="0 items now but previous run had >0; checkpoint and data left untouched")
            report["suspicious"] = True
            log.error("%s/%s: suspicious zero result, not updating", username, kind)
            return entry
        up = store.upsert_posts(posts)
        _add(entry["posts"], up.summary())
        report["delta"]["posts"] += [p.model_dump(mode="json") for p in up.delta]
        if kind == "replies":
            cu = store.upsert_reply_contexts(ctxs, changed_post_ids={p.id for p in up.delta})
            _add(entry["reply_contexts"], cu.summary())
            report["delta"]["reply_contexts"] += [c.model_dump(mode="json") for c in cu.delta]
        entry["fetched"] += len(own)
        ids_dates += own
        dates = [d for _, d in own if d]
        if dates:
            entry["oldest_seen"] = min(dates + [entry["oldest_seen"]] if entry["oldest_seen"] else dates)

        if mode == "backfill" and started_from_top and entry["pages"] == 1:
            # Record the top-of-history date now, so an exception later in a long walk cannot lose it.
            store.save_checkpoint(provider.name, username, kind, ids_with_dates=own,
                                  counts={"fetched": len(own), **up.summary()})
        more = bool(res.has_more and res.next_cursor)
        if mode == "backfill":
            backfill.update(cursor=res.next_cursor if more else None, done=not res.has_more,
                            oldest_created_at=entry["oldest_seen"] or backfill.get("oldest_created_at"),
                            pages=int(backfill.get("pages") or 0) + 1, updated_at=utcnow_iso())
            store.update_checkpoint_fields(provider.name, username, kind, backfill=backfill)
        if not more:
            # has_more without a cursor = a login wall (public_web): nothing more is reachable.
            entry["stop"] = "provider_limit" if res.has_more else "end"
            break
        # Judge by the page's LAST item, not its minimum: pinned posts sit on top of page 1 with old dates.
        if mode == "incremental" and newest_known and dates and dates[-1] <= newest_known:
            entry["stop"] = "caught_up"
            break
        if entry["pages"] >= max_pages:
            entry["stop"] = "page_budget"
            break
        cursor = res.next_cursor

    stop = entry["stop"]
    if stop == "provider_limit":
        entry["completeness"] = res.completeness.model_dump()
    else:
        done = stop in ("end", "caught_up")
        entry["completeness"] = {"complete": done, "reason": None if done else f"stopped by {stop}",
                                 "visible_limit_hit": False}
    entry.update(http_status=res.http_status, raw_ref=res.raw_ref,
                 status="ok" if entry["completeness"]["complete"] else "ok_incomplete")
    budget_stop = stop in ("page_budget", "request_budget")
    if mode == "backfill":
        # Only a walk that started at the top may move the newest date (a resumed one sees old pages only).
        advance = started_from_top
    elif not budget_stop:
        advance = True
    elif newest_known is None:
        # First-ever run and history is longer than the budget: keep the top date and hand the rest of
        # the history to the backfill (unless one is already running), instead of re-reading the same
        # first N pages forever.
        advance = True
        if not backfill.get("cursor") and not backfill.get("done"):
            backfill.update(cursor=res.next_cursor, done=False, pages=entry["pages"],
                            oldest_created_at=entry["oldest_seen"], seeded_by="incremental", updated_at=utcnow_iso())
            store.update_checkpoint_fields(provider.name, username, kind, backfill=backfill)
            log.warning("%s/%s: history exceeds the page budget; remaining pages queued for `--mode backfill`",
                        username, kind)
    else:
        advance = False
        log.warning("%s/%s: budget hit before catching up; checkpoint date not advanced", username, kind)
    if entry["fetched"] > 0 or not cp:
        store.save_checkpoint(provider.name, username, kind, ids_with_dates=ids_dates,
                              counts={"fetched": entry["fetched"], **entry["posts"]}, advance_newest=advance)
    return entry


def sync_user(provider: ThreadsProvider, store: FileStore, username: str, kinds: list[str], *,
              mode: str = "incremental", max_pages: int = 1) -> dict[str, Any]:
    """Returns a report; report['suspicious'] is True when a zero-protection tripped."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; expected one of {MODES}")
    for kind in kinds:
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}; expected one of {KINDS}")
    report: dict[str, Any] = {"username": username, "provider": provider.name, "mode": mode, "kinds": {},
                              "suspicious": False, "delta": {"posts": [], "reply_contexts": []}}
    for kind in kinds:
        report["kinds"][kind] = sync_kind(provider, store, username, kind, mode=mode,
                                          max_pages=max(1, max_pages), report=report)
    return report
