"""ImportProvider: loads data the user exported themselves (DevTools HAR or plain JSON).

Only response BODIES are read (plus the request URL to pick relevant entries). Request headers,
cookies, and everything else in a HAR are never read, stored, or printed.
"""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from threadsnap.core.models import Completeness, PaginatedResult, Post, Profile, ReplyContext
from threadsnap.providers.public_web.parser import ParseResult, decode_script, parse_objects

PROVIDER = "import_har"
SJS_RE = re.compile(r'<script[^>]*type="application/json"[^>]*data-sjs[^>]*>(.*?)</script>', re.S)
GRAPHQL_RE = re.compile(r"/(api/)?graphql", re.I)


@dataclass
class ImportBundle:
    fragments: list[dict[str, str]] = field(default_factory=list)  # {origin, kind, body}
    entries_seen: int = 0
    entries_used: int = 0


def _body_text(content: dict) -> str | None:
    text = content.get("text")
    if not isinstance(text, str):
        return None
    if content.get("encoding") == "base64":
        try:
            return base64.b64decode(text).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return None
    return text


def _json_objects(body: str) -> list[Any]:
    body = body.strip()
    if body.startswith("for (;;);"):
        body = body[len("for (;;);"):]
    try:
        return [json.loads(body)]
    except ValueError:
        out = []
        for line in body.splitlines():  # newline-delimited JSON (batched GraphQL)
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out


def load_bundle(path: str | Path) -> ImportBundle:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    b = ImportBundle()
    log = data.get("log") if isinstance(data, dict) else None
    if isinstance(log, dict) and isinstance(log.get("entries"), list):
        for e in log["entries"]:
            b.entries_seen += 1
            url = (e.get("request") or {}).get("url") or ""
            resp = e.get("response") or {}
            content = resp.get("content") or {}
            body = _body_text(content)
            if not body:
                continue
            mime = (content.get("mimeType") or "").lower()
            if GRAPHQL_RE.search(url):
                b.fragments.append({"origin": url.split("?")[0], "kind": "graphql", "body": body})
                b.entries_used += 1
            elif "html" in mime:
                scripts = [s for s in SJS_RE.findall(body) if "thread_items" in s or '"pk"' in s or "follower_count" in s]
                if scripts:
                    b.entries_used += 1
                    for s in scripts:
                        b.fragments.append({"origin": url.split("?")[0], "kind": "data-sjs", "body": s})
    else:
        b.entries_seen = 1
        b.entries_used = 1
        b.fragments.append({"origin": Path(path).name, "kind": "json", "body": json.dumps(data, ensure_ascii=False)})
    return b


def parse_bundle(bundle: ImportBundle, source_username: str, raw_ref: str | None = None) -> ParseResult:
    objs: list[Any] = []
    for f in bundle.fragments:
        if f["kind"] == "data-sjs":
            objs.append(decode_script(f["body"]))
        else:
            objs.extend(decode_script(json.dumps(o)) for o in _json_objects(f["body"]))
    return parse_objects(objs, None, provider=PROVIDER, raw_ref=raw_ref, focus_username=source_username)


class ImportProvider:
    """Read-only provider backed by a previously loaded export."""

    name = PROVIDER

    def __init__(self, path: str | Path, source_username: str,
                 raw_writer: Callable[[str, str, dict], str] | None = None):
        self.path = Path(path)
        self.source_username = source_username
        self.bundle = load_bundle(self.path)
        self.raw_ref = None
        if raw_writer:
            self.raw_ref = raw_writer("import", self.path.stem, {
                "source_file": self.path.name, "entries_seen": self.bundle.entries_seen,
                "entries_used": self.bundle.entries_used, "fragments": self.bundle.fragments})
        self.result = parse_bundle(self.bundle, source_username, self.raw_ref)

    def capabilities(self) -> dict[str, Any]:
        note = "Reads only what the supplied export contains; no network access."
        return {"provider": self.name, "auth": "n/a (user-supplied file)",
                **{m: {"supported": True, "notes": note} for m in
                   ("get_profile", "get_user_posts", "get_user_authored_replies", "get_post", "get_post_replies")}}

    def _page(self, items):
        pi = self.result.page_info or {}
        # A file has no next page to fetch: never hand out a cursor (sync would loop on the same page).
        return PaginatedResult(items=items, next_cursor=None,
                               has_more=bool(pi.get("has_next_page")),
                               completeness=Completeness(complete=not pi.get("has_next_page"),
                                                         reason="export ends at a page boundary" if pi.get("has_next_page") else None),
                               raw_ref=self.raw_ref)

    def get_profile(self, username: str) -> Profile | None:
        p = self.result.profile
        return p if p and p.username.lower() == username.lower() else None

    def get_user_posts(self, username: str, cursor: str | None = None) -> PaginatedResult[Post]:
        return self._page([p for p in self.result.posts if (p.author.username or "").lower() == username.lower()])

    def get_user_authored_replies(self, username: str, cursor: str | None = None) -> PaginatedResult[ReplyContext]:
        return self._page([c for c in self.result.reply_contexts
                           if (c.reply.author.username or "").lower() == username.lower()])

    def get_post(self, url_or_code: str) -> Post | None:
        code = url_or_code.rstrip("/").split("/")[-1]
        return next((p for p in self.result.posts if p.shortcode == code), None)

    def get_post_replies(self, url_or_code: str, cursor: str | None = None) -> PaginatedResult[Post]:
        t = self.get_post(url_or_code)
        return self._page([p for p in self.result.posts if t and p.relations.parent_post_id == t.id])
