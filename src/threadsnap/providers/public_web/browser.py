"""PublicWebBrowserProvider: an ordinary anonymous headless Chromium opens public pages and we
read the data-sjs JSON the page already shipped. Nothing else.

Hard rules (do not relax): default UA, no stealth, no login/cookies, no calling threads.com
GraphQL/API endpoints directly, no scrolling past / clicking through the login wall.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit

from threadsnap.core.models import (
    Completeness,
    PaginatedResult,
    Post,
    Profile,
    ReplyContext,
    Source,
    utcnow_iso,
)

from .parser import PROVIDER, ParseResult, parse_scripts

log = logging.getLogger("threadsnap.public_web")

BASE = "https://www.threads.com"
WALL_PATTERNS = [
    re.compile(p, re.I)
    for p in (r"Log in to see more", r"Log in or sign up to see", r"Sign up to see more")
]
DIALOG_PATTERN = re.compile(r"Log in or sign up for Threads", re.I)
SCRIPT_SEL = 'script[type="application/json"][data-sjs]'
RawWriter = Callable[[str, str, dict], str]  # (kind, slug, payload) -> raw_ref


class BlockedError(RuntimeError):
    """403/429 (or similar): stop collecting, do not try to get around it."""

    def __init__(self, status: int, url: str, excerpt: str):
        super().__init__(f"HTTP {status} for {url}: {excerpt[:300]!r}")
        self.status, self.url, self.excerpt = status, url, excerpt


class NotSupported(NotImplementedError):
    pass


@dataclass
class PageCapture:
    url: str
    final_url: str | None = None
    status: int | None = None
    scripts: list[str] = field(default_factory=list)
    body_text: str = ""
    meta: dict[str, str] = field(default_factory=dict)
    wall: bool = False
    seconds: float = 0.0
    error: str | None = None


ALLOWED_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
POST_PATH_RE = re.compile(r"^/(?:@([A-Za-z0-9._]{1,30})/)?post/([A-Za-z0-9_-]{1,64})/?$")


def validate_username(username: str) -> str:
    u = (username or "").strip().lstrip("@")
    if not USERNAME_RE.fullmatch(u):
        raise ValueError(f"invalid Threads username: {username!r}")
    return u


def normalize_post_ref(url_or_code: str) -> tuple[str, str]:
    """-> (page_url rebuilt from BASE, shortcode). Raises ValueError on anything suspicious."""
    s = (url_or_code or "").strip()
    if SHORTCODE_RE.fullmatch(s):
        return f"{BASE}/post/{s}", s
    parts = urlsplit(s)
    if parts.scheme != "https" or (parts.hostname or "") not in ALLOWED_HOSTS or parts.username or parts.password:
        raise ValueError(f"not an https threads.com post URL or shortcode: {url_or_code!r}")
    try:
        if parts.port not in (None, 443):
            raise ValueError(f"unexpected port in URL: {url_or_code!r}")
    except ValueError as e:
        raise ValueError(f"invalid URL: {url_or_code!r}") from e
    m = POST_PATH_RE.fullmatch(parts.path)
    if not m:
        raise ValueError(f"URL path is not a post path: {url_or_code!r}")
    user, code = m.group(1), m.group(2)
    return (f"{BASE}/@{user}/post/{code}" if user else f"{BASE}/post/{code}"), code


def _compact_followers(text: str) -> int | None:
    m = re.search(r"([\d.,]+)\s*([KMB]?)\s+Followers", text, re.I)
    if not m:
        return None
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[m.group(2).upper()]
    try:
        return int(round(float(m.group(1).replace(",", "")) * mult))
    except ValueError:
        return None


class PublicWebBrowserProvider:
    name = PROVIDER

    def __init__(self, raw_writer: RawWriter | None = None, *, min_interval: float = 3.0,
                 max_retries: int = 2, timeout_ms: int = 45_000, max_pages: int = 20,
                 headless: bool = True, backoff_base: float = 2.0):
        self.raw_writer = raw_writer
        self.min_interval = max(3.0, min_interval)  # hard floor: >= 3 s between requests
        self.max_retries = max_retries
        self.timeout_ms = timeout_ms
        self.max_pages = max_pages
        self.headless = headless
        self.backoff_base = backoff_base
        self.fetch_log: list[dict[str, Any]] = []
        self._pw = self._browser = self._ctx = None
        self._last_request = 0.0
        self._pages_opened = 0

    # ---- lifecycle ---------------------------------------------------------
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        for obj in (self._ctx, self._browser):
            try:
                if obj:
                    obj.close()
            except Exception:  # noqa: BLE001
                pass
        if self._pw:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
        self._pw = self._browser = self._ctx = None

    def _ensure(self):
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            # Default Chromium UA, no overrides, no cookies/storage, no stealth.
            self._browser = self._pw.chromium.launch(headless=self.headless)
            self._ctx = self._browser.new_context()

    # ---- capabilities ------------------------------------------------------
    def capabilities(self) -> dict[str, Any]:
        limit = ("Anonymous page only: a handful of items before the login wall; no pagination "
                 "(cursor paging needs login/GraphQL, which this provider never does).")
        return {
            "provider": self.name,
            "auth": "none (anonymous browser)",
            "get_profile": {"supported": True, "notes": "followers/bio from SSR JSON, falls back to meta tags; may be null."},
            "get_user_posts": {"supported": True, "pagination": False, "notes": limit},
            "get_user_authored_replies": {"supported": True, "pagination": False,
                                          "notes": limit + " Root post body is usually absent (only root author)."},
            "get_post": {"supported": True, "notes": "Main post if present in page JSON."},
            "get_post_replies": {"supported": True, "pagination": False,
                                 "notes": "Only the few replies embedded in the page before the login wall."},
            "rate_limit": f">= {self.min_interval}s between page opens; {self.max_retries} retries; abort on 403/429",
        }

    # ---- fetching ----------------------------------------------------------
    def _throttle(self):
        wait = self.min_interval - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)

    def _open_once(self, url: str) -> PageCapture:
        self._ensure()
        if self._pages_opened >= self.max_pages:
            raise RuntimeError(f"page-open budget exhausted ({self.max_pages})")
        self._throttle()
        self._pages_opened += 1
        self._last_request = time.monotonic()
        t0 = time.monotonic()
        cap = PageCapture(url=url)
        page = self._ctx.new_page()
        try:
            resp = page.goto(url, wait_until="load", timeout=self.timeout_ms)
            cap.status = resp.status if resp else None
            cap.final_url = page.url
            if cap.status in (403, 429):
                cap.body_text = _safe_text(page)
                return cap
            try:  # wait until a script carrying thread data shows up (best effort)
                page.wait_for_function(
                    "() => [...document.querySelectorAll('%s')].some(e => e.textContent.includes('thread_items'))" % SCRIPT_SEL,
                    timeout=10_000)
            except Exception:  # noqa: BLE001
                pass
            try:
                page.wait_for_load_state("networkidle", timeout=5_000)
            except Exception:  # noqa: BLE001
                pass
            cap.scripts = page.eval_on_selector_all(SCRIPT_SEL, "els => els.map(e => e.textContent)")
            cap.body_text = _safe_text(page)
            cap.meta = {k: v for k, v in page.evaluate(
                "() => Object.fromEntries([...document.querySelectorAll('meta')]"
                ".map(m => [m.getAttribute('property')||m.getAttribute('name'), m.getAttribute('content')])"
                ".filter(x => x[0] && x[1]))").items() if k in ("og:title", "og:description", "description", "og:url")}
            cap.wall = any(p.search(cap.body_text) for p in WALL_PATTERNS)
            return cap
        finally:
            cap.seconds = round(time.monotonic() - t0, 2)
            page.close()

    def fetch(self, url: str) -> PageCapture:
        attempt = 0
        while True:
            try:
                cap = self._open_once(url)
                err = None
            except RuntimeError:
                raise
            except Exception as e:  # noqa: BLE001  (timeouts, network)
                cap, err = PageCapture(url=url, error=repr(e)), repr(e)
            self.fetch_log.append({"url": url, "status": cap.status, "seconds": cap.seconds,
                                   "wall": cap.wall, "error": err or cap.error, "attempt": attempt})
            if cap.status in (403, 429):
                log.error("blocked: HTTP %s for %s; body: %s", cap.status, url, cap.body_text[:500])
                raise BlockedError(cap.status, url, cap.body_text)
            retryable = err is not None or (cap.status or 0) >= 500
            if not retryable or attempt >= self.max_retries:
                if err and not cap.error:
                    cap.error = err
                return cap
            delay = self.backoff_base * (2 ** attempt)
            log.warning("retry %d for %s in %.1fs (%s)", attempt + 1, url, delay, err or cap.status)
            time.sleep(delay)
            attempt += 1

    # ---- raw + parse -------------------------------------------------------
    def _save_raw(self, kind: str, slug: str, cap: PageCapture) -> str | None:
        if not self.raw_writer:
            return None
        keep = [s for s in cap.scripts if "thread_items" in s or '"follower_count"' in s or '"pk"' in s]
        return self.raw_writer(kind, slug, {
            "url": cap.url, "final_url": cap.final_url, "http_status": cap.status,
            "fetched_at": utcnow_iso(), "login_wall": cap.wall, "meta": cap.meta,
            "scripts": keep, "script_count_total": len(cap.scripts),
        })

    def _load(self, kind: str, slug: str, url: str, username: str | None = None) -> tuple[PageCapture, ParseResult, str | None]:
        cap = self.fetch(url)
        raw_ref = self._save_raw(kind, slug, cap)
        res = parse_scripts(cap.scripts, url, raw_ref=raw_ref, focus_username=username)
        return cap, res, raw_ref

    @staticmethod
    def _completeness(cap: PageCapture, res: ParseResult, n: int) -> Completeness:
        reasons = []
        if cap.error and not cap.scripts:
            reasons.append(f"fetch failed: {cap.error}")
        elif cap.status and cap.status >= 400:
            reasons.append(f"HTTP {cap.status}")
        elif not cap.scripts:
            reasons.append("no data-sjs scripts found (empty shell?)")
        if cap.wall:
            reasons.append(f"login wall reached; only the {n} item(s) visible anonymously were collected")
        if res.page_info and res.page_info.get("has_next_page") and not cap.wall:
            reasons.append("more items exist but paging requires login, which this provider does not use")
        return Completeness(complete=not reasons, reason="; ".join(reasons) or None,
                            visible_limit_hit=cap.wall or bool(res.page_info and res.page_info.get("has_next_page")))

    def _paginated(self, cap, res, items, raw_ref, cursor) -> PaginatedResult:
        if cursor:
            raise NotSupported("cursor paging is not supported by the public web provider")
        pi = res.page_info or {}
        # The anonymous page may expose an end_cursor, but this provider cannot use it: never hand it out.
        return PaginatedResult(items=items, next_cursor=None,
                               has_more=bool(pi.get("has_next_page")) or cap.wall,
                               completeness=self._completeness(cap, res, len(items)),
                               http_status=cap.status, raw_ref=raw_ref)

    # ---- public API --------------------------------------------------------
    def get_profile(self, username: str) -> Profile | None:
        username = validate_username(username)
        cap, res, raw_ref = self._load("profile", username, f"{BASE}/@{username}", username)
        prof = res.profile
        if prof is None and cap.meta.get("og:description"):
            prof = Profile(username=username, followers=_compact_followers(cap.meta["og:description"]),
                           profile_url=f"{BASE}/@{username}", source=Source(provider=self.name, raw_ref=raw_ref))
        return prof

    def get_user_posts(self, username: str, cursor: str | None = None) -> PaginatedResult[Post]:
        username = validate_username(username)
        cap, res, raw_ref = self._load("posts", username, f"{BASE}/@{username}", username)
        items = [p for p in res.posts if (p.author.username or "").lower() == username.lower()]
        return self._paginated(cap, res, items, raw_ref, cursor)

    def get_user_authored_replies(self, username: str, cursor: str | None = None) -> PaginatedResult[ReplyContext]:
        username = validate_username(username)
        cap, res, raw_ref = self._load("replies", username, f"{BASE}/@{username}/replies", username)
        return self._paginated(cap, res, res.reply_contexts, raw_ref, cursor)

    def get_post_with_replies(self, url_or_code: str) -> tuple[Post | None, PaginatedResult[Post]]:
        """One page open: the post itself plus the other-user replies embedded in the page."""
        url, code = normalize_post_ref(url_or_code)
        cap, res, raw_ref = self._load("post", code, url)
        if DIALOG_PATTERN.search(cap.body_text):
            cap.wall = True  # post pages show the login dialog once the few embedded replies end
        target = next((p for p in res.posts if p.shortcode == code), None)
        items = [p for p in res.posts if target and p.relations.parent_post_id == target.id]
        out = self._paginated(cap, res, items, raw_ref, None)
        if target is None:
            out.completeness = Completeness(complete=False, visible_limit_hit=cap.wall,
                                            reason="requested post not found in page JSON; " + (out.completeness.reason or ""))
        return target, out

    def get_post(self, url_or_code: str) -> Post | None:
        return self.get_post_with_replies(url_or_code)[0]

    def get_post_replies(self, url_or_code: str, cursor: str | None = None) -> PaginatedResult[Post]:
        if cursor:
            raise NotSupported("cursor paging is not supported by the public web provider")
        return self.get_post_with_replies(url_or_code)[1]


def _safe_text(page) -> str:
    try:
        return page.inner_text("body")
    except Exception:  # noqa: BLE001
        return ""
