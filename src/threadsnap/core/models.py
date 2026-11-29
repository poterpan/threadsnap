"""Provider-independent data model. Missing values are always None (never guessed)."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Generic, Literal, TypeVar
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

SCHEMA_VERSION = "1.0"

T = TypeVar("T")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_to_iso(ts: int | float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def strip_query(url: str | None) -> str | None:
    """URL without volatile query string / fragment (CDN signatures change per fetch)."""
    if not url:
        return None
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}{p.path}"


_WS = re.compile(r"\s+")


def media_key(url: str | None) -> str | None:
    u = strip_query(url)
    return u.rstrip("/").rsplit("/", 1)[-1] if u else None


def compute_content_hash(text: str | None, media: list["Media"]) -> str:
    norm = _WS.sub(" ", (text or "")).strip()
    # Media identity = file name only: the CDN host/path differs by where the fetch ran
    # (scontent-sea5 from a US runner vs scontent-tpe5 from Taiwan) and must not look like an edit.
    urls = sorted(filter(None, (media_key(m.url) for m in media)))
    payload = norm + "\n" + "\n".join(urls)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Author(BaseModel):
    id: str | None = None
    username: str | None = None
    display_name: str | None = None


class Relations(BaseModel):
    parent_post_id: str | None = None
    parent_author_username: str | None = None
    root_post_id: str | None = None
    root_author_username: str | None = None
    quoted_post_id: str | None = None
    reposted_post_id: str | None = None


class Metrics(BaseModel):
    likes: int | None = None
    replies: int | None = None
    reposts: int | None = None
    quotes: int | None = None


class Media(BaseModel):
    type: Literal["image", "video", "other"] = "other"
    url: str | None = None
    width: int | None = None
    height: int | None = None


class Source(BaseModel):
    provider: str
    schema_version: str = SCHEMA_VERSION
    raw_ref: str | None = None


class Post(BaseModel):
    id: str
    shortcode: str | None = None
    url: str | None = None
    author: Author
    text: str | None = None
    created_at: str | None = None
    collected_at: str = Field(default_factory=utcnow_iso)
    type: Literal["post", "reply", "quote", "repost"] = "post"
    relations: Relations = Field(default_factory=Relations)
    metrics: Metrics | None = None
    media: list[Media] = Field(default_factory=list)
    content_hash: str = ""
    source: Source

    def finalize(self) -> "Post":
        self.content_hash = compute_content_hash(self.text, self.media)
        return self


class Profile(BaseModel):
    id: str | None = None
    username: str
    display_name: str | None = None
    bio: str | None = None
    followers: int | None = None
    is_verified: bool | None = None
    profile_url: str | None = None
    collected_at: str = Field(default_factory=utcnow_iso)
    source: Source


class Completeness(BaseModel):
    complete: bool = True
    reason: str | None = None
    visible_limit_hit: bool = False


class PaginatedResult(BaseModel, Generic[T]):
    items: list[T] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    completeness: Completeness = Field(default_factory=Completeness)
    http_status: int | None = None
    raw_ref: str | None = None


class ReplyContext(BaseModel):
    """An authored reply paired with its parent (and root, when visible).

    `reply` is a reply AUTHORED BY the tracked account (not a comment under their post).
    """

    reply: Post
    parent: Post | None = None
    root: Post | None = None
    root_author_username: str | None = None
