"""File-based storage: raw captures, normalized JSONL, checkpoints. All writes are tmp + atomic rename."""
from __future__ import annotations

import gzip
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from threadsnap.core.models import Media, Post, ReplyContext, compute_content_hash, utcnow_iso

SEEN_IDS_MAX = 500


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def slugify(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")[:80] or "x"


@dataclass
class UpsertResult:
    new: list = field(default_factory=list)
    changed_text: list = field(default_factory=list)
    changed_metrics: list = field(default_factory=list)
    unchanged: int = 0

    @property
    def delta(self) -> list:
        """New or content-changed items (what a downstream analyzer should reprocess)."""
        seen, out = set(), []
        for x in [*self.new, *self.changed_text]:
            key = id(x)
            if key not in seen:
                seen.add(key)
                out.append(x)
        return out

    def summary(self) -> dict[str, int]:
        return {
            "new": len(self.new),
            "changed_text": len(self.changed_text),
            "changed_metrics": len(self.changed_metrics),
            "unchanged": self.unchanged,
        }


class FileStore:
    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir)

    # ---- raw ---------------------------------------------------------------
    def write_raw(self, run_id: str, kind: str, slug: str, payload: dict[str, Any]) -> str:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        base = f"raw/{day}/{run_id}/{kind}_{slugify(slug)}"
        rel, n = f"{base}.json.gz", 1
        while (self.root / rel).exists():  # paged fetches reuse kind+slug: never overwrite an earlier page
            n += 1
            rel = f"{base}_{n:04d}.json.gz"
        data = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        atomic_write_bytes(self.root / rel, data)
        return rel

    # ---- normalized --------------------------------------------------------
    def _jsonl_path(self, name: str) -> Path:
        return self.root / "normalized" / name

    def _load_jsonl(self, name: str, key: str) -> dict[str, dict]:
        p = self._jsonl_path(name)
        out: dict[str, dict] = {}
        if p.exists():
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip():
                    try:
                        rec = json.loads(line)
                    except ValueError as e:
                        raise ValueError(f"{p}:{n}: corrupt JSONL line ({e})") from e
                    out[rec[key]] = rec
        return out

    def _save_jsonl(self, name: str, recs: dict[str, dict]) -> None:
        text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=False) + "\n" for r in recs.values())
        atomic_write_text(self._jsonl_path(name), text)

    def load_posts(self) -> dict[str, dict]:
        return self._load_jsonl("posts.jsonl", "id")

    def load_reply_contexts(self) -> dict[str, dict]:
        return self._load_jsonl("reply_contexts.jsonl", "reply_id")

    def upsert_posts(self, posts: Iterable[Post], now: str | None = None) -> UpsertResult:
        now = now or utcnow_iso()
        recs = self.load_posts()
        res = UpsertResult()
        seen_in_batch: set[str] = set()
        for p in posts:
            if p.id in seen_in_batch:
                continue
            seen_in_batch.add(p.id)
            new = p.model_dump(mode="json")
            old = recs.get(p.id)
            if old is None:
                new.update(first_seen_at=now, last_seen_at=now, content_changed_at=None, metrics_changed_at=None)
                recs[p.id] = new
                res.new.append(p)
                continue
            # Re-hash the stored version with today's rule, so a hashing change never reads as an edit.
            old_hash = compute_content_hash(old.get("text"), [Media(**m) for m in old.get("media") or []])
            if old.get("content_hash") != old_hash:
                old["content_hash"] = old_hash
            text_changed = old_hash != new["content_hash"] and new.get("text") is not None
            metrics_changed = new.get("metrics") is not None and new["metrics"] != old.get("metrics")
            merged = dict(old)
            # fill / refresh without overwriting known values by None
            for k, v in new.items():
                if k in ("text", "content_hash", "media", "metrics", "collected_at"):
                    continue
                if k == "relations":
                    rel = dict(old.get("relations") or {})
                    for rk, rv in v.items():
                        if rv is not None:
                            rel[rk] = rv
                    merged["relations"] = rel
                elif v is not None:
                    merged[k] = v if k != "source" else v
            if text_changed:
                merged.update(text=new["text"], media=new["media"], content_hash=new["content_hash"],
                              content_changed_at=now)
                res.changed_text.append(p)
            elif old.get("text") is None and new.get("text") is not None:
                merged.update(text=new["text"], media=new["media"], content_hash=new["content_hash"])
            if metrics_changed:
                merged.update(metrics=new["metrics"], metrics_changed_at=now)
                res.changed_metrics.append(p)
            merged["collected_at"] = new["collected_at"]
            merged["last_seen_at"] = now
            recs[p.id] = merged
            if not text_changed and not metrics_changed:
                res.unchanged += 1
        self._save_jsonl("posts.jsonl", recs)
        return res

    def upsert_reply_contexts(self, contexts: Iterable[ReplyContext], changed_post_ids: set[str] | None = None,
                              now: str | None = None) -> UpsertResult:
        now = now or utcnow_iso()
        changed_post_ids = changed_post_ids or set()
        recs = self.load_reply_contexts()
        res = UpsertResult()
        seen: set[str] = set()
        for c in contexts:
            rid = c.reply.id
            if rid in seen:
                continue
            seen.add(rid)
            new = {
                "reply_id": rid,
                "parent_id": c.parent.id if c.parent else c.reply.relations.parent_post_id,
                "root_id": c.root.id if c.root else c.reply.relations.root_post_id,
                "root_author_username": c.root_author_username,
                "reply_author_username": c.reply.author.username,
                "parent_author_username": c.parent.author.username if c.parent else c.reply.relations.parent_author_username,
            }
            old = recs.get(rid)
            if old is None:
                new.update(first_seen_at=now, last_seen_at=now)
                recs[rid] = new
                res.new.append(c)
                continue
            merged = dict(old)
            for k, v in new.items():
                if v is not None:
                    merged[k] = v
            structural = any(old.get(k) != merged.get(k) for k in new)
            related_changed = rid in changed_post_ids or (new["parent_id"] in changed_post_ids)
            merged["last_seen_at"] = now
            recs[rid] = merged
            if structural or related_changed:
                res.changed_text.append(c)
            else:
                res.unchanged += 1
        self._save_jsonl("reply_contexts.jsonl", recs)
        return res

    # ---- checkpoints -------------------------------------------------------
    def checkpoint_path(self, provider: str, username: str, kind: str) -> Path:
        return self.root / "checkpoints" / slugify(provider) / slugify(username) / f"{slugify(kind)}.json"

    def load_checkpoint(self, provider: str, username: str, kind: str) -> dict | None:
        p = self.checkpoint_path(provider, username, kind)
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def is_suspicious_zero(self, provider: str, username: str, kind: str, count: int) -> bool:
        """0 items now but >0 last successful time: treat as suspicious (do not advance checkpoint)."""
        if count > 0:
            return False
        cp = self.load_checkpoint(provider, username, kind)
        return bool(cp and (cp.get("last_counts") or {}).get("fetched", 0) > 0)

    def save_checkpoint(self, provider: str, username: str, kind: str, *, ids_with_dates: list[tuple[str, str | None]],
                        counts: dict[str, int], now: str | None = None, advance_newest: bool = True) -> dict:
        """``advance_newest=False``: record the run but keep ``newest_created_at`` (the run left a gap).
        Fields this method does not own (e.g. ``backfill``) are preserved."""
        now = now or utcnow_iso()
        prev = self.load_checkpoint(provider, username, kind) or {}
        dates = [d for _, d in ids_with_dates if d] if advance_newest else []
        newest = max([*dates, prev.get("newest_created_at") or ""]) or None
        seen = list(dict.fromkeys([i for i, _ in ids_with_dates] + list(prev.get("seen_ids") or [])))[:SEEN_IDS_MAX]
        cp = {
            **prev,
            "provider": provider,
            "username": username,
            "kind": kind,
            "newest_created_at": newest,
            "last_success_at": now,
            "seen_ids": seen,
            "last_counts": counts,
        }
        atomic_write_text(self.checkpoint_path(provider, username, kind), json.dumps(cp, ensure_ascii=False, indent=1) + "\n")
        return cp

    def update_checkpoint_fields(self, provider: str, username: str, kind: str, **fields: Any) -> dict:
        """Merge extra fields (e.g. the backfill cursor) without touching the sync bookkeeping."""
        cp = {**(self.load_checkpoint(provider, username, kind) or {"provider": provider, "username": username,
                                                                     "kind": kind}), **fields}
        atomic_write_text(self.checkpoint_path(provider, username, kind), json.dumps(cp, ensure_ascii=False, indent=1) + "\n")
        return cp
