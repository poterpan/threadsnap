"""Pure-function parser for Threads Relay/SSR JSON blobs (``<script data-sjs>`` contents).

No network, no browser. Post objects are recognised by *shape* (pk, code, user.username,
text_post_app_info) anywhere in the tree, so the parser does not depend on a fixed path.
Thread grouping is taken from any ``thread_items`` lists encountered.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from threadsnap.core.models import (
    Author,
    Media,
    Metrics,
    Post,
    Profile,
    Relations,
    ReplyContext,
    Source,
    epoch_to_iso,
    utcnow_iso,
)

PROVIDER = "public_web"
_USER_IN_URL = re.compile(r"threads\.(?:com|net)/@([A-Za-z0-9._]+)")


@dataclass
class ParseResult:
    posts: list[Post] = field(default_factory=list)
    reply_contexts: list[ReplyContext] = field(default_factory=list)
    page_info: dict | None = None
    profile: Profile | None = None
    groups: list[list[str]] = field(default_factory=list)  # ordered post ids per thread_items


def decode_script(text: str) -> Any | None:
    """json.loads, repeated while the result is still a JSON string (double encoding)."""
    obj: Any = text
    for _ in range(4):
        if not isinstance(obj, str):
            return obj
        try:
            obj = json.loads(obj)
        except (ValueError, TypeError):
            return None
    return obj if not isinstance(obj, str) else None


def is_post_shape(o: Any) -> bool:
    if not isinstance(o, dict):
        return False
    user = o.get("user")
    return (
        bool(o.get("pk"))
        and bool(o.get("code"))
        and isinstance(user, dict)
        and bool(user.get("username"))
        and isinstance(o.get("text_post_app_info"), dict)
    )


def _is_profile_shape(o: Any) -> bool:
    return (
        isinstance(o, dict)
        and isinstance(o.get("username"), str)
        and "follower_count" in o
        and "code" not in o
    )


def _walk(o: Any, visit_dict) -> None:
    stack = [o]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            visit_dict(cur)
            # carousel_media children look post-like but are just media attachments
            stack.extend(v for k, v in reversed(list(cur.items())) if k != "carousel_media")
        elif isinstance(cur, list):
            stack.extend(reversed(cur))


def _best_candidate(cands: Any) -> dict | None:
    if not isinstance(cands, list):
        return None
    cands = [c for c in cands if isinstance(c, dict) and c.get("url")]
    if not cands:
        return None
    return max(cands, key=lambda c: (c.get("width") or 0))


def _media_of(node: dict) -> list[Media]:
    out: list[Media] = []

    def one(n: dict) -> Media | None:
        vids = n.get("video_versions")
        if isinstance(vids, list) and vids and isinstance(vids[0], dict) and vids[0].get("url"):
            v = vids[0]
            return Media(
                type="video",
                url=v["url"],
                width=v.get("width") or n.get("original_width"),
                height=v.get("height") or n.get("original_height"),
            )
        c = _best_candidate((n.get("image_versions2") or {}).get("candidates"))
        if c:
            return Media(
                type="image",
                url=c["url"],
                width=c.get("width") or n.get("original_width"),
                height=c.get("height") or n.get("original_height"),
            )
        return None

    car = node.get("carousel_media")
    if isinstance(car, list) and car:
        for item in car:
            if isinstance(item, dict):
                m = one(item)
                if m:
                    out.append(m)
    else:
        m = one(node)
        if m:
            out.append(m)
    return out


def _text_of(node: dict) -> str | None:
    cap = node.get("caption")
    if isinstance(cap, dict) and cap.get("text") is not None:
        return cap["text"]
    frags = ((node.get("text_post_app_info") or {}).get("text_fragments") or {}).get("fragments")
    if isinstance(frags, list):
        parts = [f.get("plaintext") for f in frags if isinstance(f, dict) and f.get("plaintext")]
        if parts:
            return "".join(parts)
    return None


def _ref_pk(x: Any) -> str | None:
    if isinstance(x, dict):
        v = x.get("pk") or x.get("id")
        if v:
            return str(v).split("_")[0]
    return None


def _int(x: Any) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def post_from_node(node: dict, provider: str, raw_ref: str | None, collected_at: str) -> Post:
    tpa = node["text_post_app_info"]
    user = node["user"]
    share = tpa.get("share_info") or {}
    quoted = _ref_pk(share.get("quoted_post"))
    reposted = _ref_pk(share.get("reposted_post"))
    rta = tpa.get("reply_to_author") or {}
    rpa = tpa.get("root_post_author") or {}
    is_reply = bool(tpa.get("is_reply"))
    # A reply may also quote another post; it is still a reply (quoted id kept in relations).
    ptype = "repost" if reposted else "reply" if is_reply else "quote" if quoted else "post"
    metrics = Metrics(
        likes=_int(node.get("like_count")),
        replies=_int(tpa.get("direct_reply_count")),
        reposts=_int(tpa.get("repost_count")),
        quotes=_int(tpa.get("quote_count")),
    )
    if all(v is None for v in metrics.model_dump().values()):
        metrics = None
    code = node["code"]
    uname = user["username"]
    return Post(
        id=str(node["pk"]),
        shortcode=code,
        url=f"https://www.threads.com/@{uname}/post/{code}",
        author=Author(id=str(user.get("pk") or user.get("id") or "") or None, username=uname,
                      display_name=user.get("full_name") or None),
        text=_text_of(node),
        created_at=epoch_to_iso(node.get("taken_at")),
        collected_at=collected_at,
        type=ptype,
        relations=Relations(
            parent_post_id=str(tpa["reply_to_post_id"]) if tpa.get("reply_to_post_id") else None,
            parent_author_username=rta.get("username"),
            root_post_id=None,
            root_author_username=rpa.get("username"),
            quoted_post_id=quoted,
            reposted_post_id=reposted,
        ),
        metrics=metrics,
        media=_media_of(node),
        source=Source(provider=provider, raw_ref=raw_ref),
    ).finalize()


def _merge(a: Post, b: Post) -> Post:
    """Keep a; fill gaps from b (same id seen twice)."""
    for fname in ("text", "created_at", "metrics", "shortcode", "url"):
        if getattr(a, fname) is None and getattr(b, fname) is not None:
            setattr(a, fname, getattr(b, fname))
    if not a.media and b.media:
        a.media = b.media
    for k, v in b.relations.model_dump().items():
        if getattr(a.relations, k) is None and v is not None:
            setattr(a.relations, k, v)
    return a.finalize()


def parse_scripts(
    scripts: Iterable[str],
    source_url: str | None = None,
    *,
    provider: str = PROVIDER,
    raw_ref: str | None = None,
    focus_username: str | None = None,
    collected_at: str | None = None,
) -> ParseResult:
    """Parse decoded data-sjs contents. See module docstring.

    ``focus_username`` (default: inferred from ``source_url``) selects whose authored
    replies become ReplyContexts.
    """
    return parse_objects(
        (decode_script(s) for s in scripts),
        source_url,
        provider=provider,
        raw_ref=raw_ref,
        focus_username=focus_username,
        collected_at=collected_at,
    )


def parse_objects(
    objects: Iterable[Any],
    source_url: str | None = None,
    *,
    provider: str = PROVIDER,
    raw_ref: str | None = None,
    focus_username: str | None = None,
    collected_at: str | None = None,
) -> ParseResult:
    collected_at = collected_at or utcnow_iso()
    if focus_username is None and source_url:
        m = _USER_IN_URL.search(source_url)
        focus_username = m.group(1) if m else None

    posts: dict[str, Post] = {}
    order: list[str] = []
    groups: list[list[str]] = []
    page_info: dict | None = None
    profile_node: dict | None = None

    def add(node: dict) -> str:
        p = post_from_node(node, provider, raw_ref, collected_at)
        if p.id in posts:
            _merge(posts[p.id], p)
        else:
            posts[p.id] = p
            order.append(p.id)
        return p.id

    def visit(d: dict) -> None:
        nonlocal page_info, profile_node
        if is_post_shape(d):
            add(d)
        ti = d.get("thread_items")
        if isinstance(ti, list):
            ids = []
            for item in ti:
                node = item.get("post") if isinstance(item, dict) else None
                if is_post_shape(node):
                    ids.append(str(node["pk"]))
            if ids:
                groups.append(ids)
        if page_info is None and "has_next_page" in d and "end_cursor" in d:
            page_info = {"end_cursor": d.get("end_cursor"), "has_next_page": bool(d.get("has_next_page"))}
        if profile_node is None and _is_profile_shape(d):
            profile_node = d

    for obj in objects:
        if obj is not None:
            _walk(obj, visit)

    # Fallback parent: previous item of the same thread_items group, author matching reply_to_author.
    for ids in groups:
        for prev_id, cur_id in zip(ids, ids[1:]):
            cur, prev = posts.get(cur_id), posts.get(prev_id)
            if cur and prev and cur.type in ("reply", "quote", "repost") and cur.relations.parent_post_id is None:
                rta = cur.relations.parent_author_username
                if rta is not None and rta == prev.author.username:
                    cur.relations.parent_post_id = prev.id

    # Fill parent author from known parent; derive root by walking up known parents.
    for pid in order:
        p = posts[pid]
        r = p.relations
        parent = posts.get(r.parent_post_id) if r.parent_post_id else None
        if parent and r.parent_author_username is None:
            r.parent_author_username = parent.author.username
        if p.type == "reply" or r.parent_post_id:
            seen = {pid}
            cur = p
            while cur.relations.parent_post_id and cur.relations.parent_post_id not in seen:
                nxt = posts.get(cur.relations.parent_post_id)
                if nxt is None:
                    break
                seen.add(nxt.id)
                cur = nxt
            if cur is not p and cur.relations.parent_post_id is None and cur.type != "reply":
                r.root_post_id = cur.id
                r.root_author_username = cur.author.username

    result = ParseResult(posts=[posts[i] for i in order], page_info=page_info, groups=groups)

    if profile_node:
        result.profile = Profile(
            id=str(profile_node.get("pk") or profile_node.get("id") or "") or None,
            username=profile_node["username"],
            display_name=profile_node.get("full_name") or None,
            bio=profile_node.get("biography") or None,
            followers=_int(profile_node.get("follower_count")),
            is_verified=profile_node.get("is_verified") if isinstance(profile_node.get("is_verified"), bool) else None,
            profile_url=f"https://www.threads.com/@{profile_node['username']}",
            collected_at=collected_at,
            source=Source(provider=provider, raw_ref=raw_ref),
        )

    if focus_username:
        for pid in order:
            p = posts[pid]
            if p.type == "reply" and (p.author.username or "").lower() == focus_username.lower():
                parent = posts.get(p.relations.parent_post_id) if p.relations.parent_post_id else None
                root = posts.get(p.relations.root_post_id) if p.relations.root_post_id else None
                result.reply_contexts.append(
                    ReplyContext(
                        reply=p,
                        parent=parent,
                        root=root,
                        root_author_username=p.relations.root_author_username
                        or (root.author.username if root else None),
                    )
                )
    return result
