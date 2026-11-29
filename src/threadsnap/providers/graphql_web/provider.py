"""LoggedOutGraphQLProvider: cursor-paged profile tabs through the web app's own GraphQL endpoint,
called from inside an ordinary headless Chromium page that is NOT logged in.

How it works: open ``/@user/replies`` like any visitor, take the ``lsd`` token and ``csrftoken``
cookie that page was issued, harvest the persisted-query catalogue from the bundles it loaded
(see ``ops.py``), then ``fetch('/graphql/query')`` from that page with the same request shape the
logged-out web app uses. Responses carry ``thread_items`` and are parsed by the shared parser.

Boundaries (decided 2026-11-26, keep them):
- real Chromium, default UA, no stealth plugins, no TLS-fingerprint spoofing;
- no login, no session cookies, no invented tokens (only what threads.com issued to this page);
- no proxy/IP rotation; >= 3 s (+ jitter) between requests;
- HTTP 401/403/429 or a non-JSON body = stop immediately (BlockedError), never escalate.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Any, Callable

from threadsnap.core.models import Completeness, PaginatedResult, Post, Profile, ReplyContext, utcnow_iso
from threadsnap.core.provider import BudgetExhausted, SchemaDriftError
from threadsnap.providers.public_web.browser import BASE, BlockedError, NotSupported, validate_username
from threadsnap.providers.public_web.parser import ParseResult, decode_script, parse_objects, parse_scripts

from .ops import OpsCatalog, harvest

log = logging.getLogger("threadsnap.graphql_web")

PROVIDER = "graphql_web"
REPLIES_Q = "BarcelonaProfileRepliesTabRefetchableDirectQuery"
POSTS_Q = "BarcelonaProfileThreadsTabRefetchableDirectQuery"
USED_QUERIES = {REPLIES_Q, POSTS_Q}
TAB_PATHS = {REPLIES_Q: "/replies", POSTS_Q: ""}  # the profile tab whose bundle carries each query
APP_ID = "238260118697367"  # public web-app id, sent by every threads.com page
ASBD_ID = "359341"
PAGE_SIZE = 25  # the server clamps profile tabs to 25 threads per page
LSD_RE = re.compile(r'"LSD",\[\],\{"token":"([^"]+)"')
SCRIPT_SEL = 'script[type="application/json"][data-sjs]'
RawWriter = Callable[[str, str, dict], str]

_FETCH_JS = """async ({form, headers}) => {
  const r = await fetch('/graphql/query', {method: 'POST', credentials: 'include',
      headers: {'content-type': 'application/x-www-form-urlencoded', ...headers},
      body: new URLSearchParams(form).toString()});
  return {status: r.status, text: await r.text()};
}"""


NET_RETRIES = 3
TRANSIENT_NET = ("ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED", "ERR_NETWORK_CHANGED", "ERR_CONNECTION_RESET",
                 "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_TIMED_OUT", "ERR_TIMED_OUT", "ERR_ADDRESS_UNREACHABLE")


class _Session:
    def __init__(self, username: str, user_id: str, lsd: str, csrftoken: str, scripts: list[str], ssr: list[str]):
        self.username, self.user_id, self.lsd, self.csrftoken = username, user_id, lsd, csrftoken
        self.script_urls, self.ssr = scripts, ssr


def _find_user_id(objs: list[Any], username: str) -> str | None:
    stack = list(objs)
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if o.get("username") == username and (o.get("pk") or o.get("id")):
                return str(o.get("pk") or o.get("id"))
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return None


class LoggedOutGraphQLProvider:
    name = PROVIDER

    def __init__(self, raw_writer: RawWriter | None = None, *, ops_cache: str | Path | None = None,
                 min_interval: float = 3.0, jitter: float = 1.5, timeout_ms: int = 45_000,
                 max_requests: int = 400, headless: bool = True):
        self.raw_writer = raw_writer
        self.ops_cache = ops_cache
        self.min_interval = max(3.0, min_interval)  # hard floor
        self.jitter = max(0.0, jitter)
        self.timeout_ms = timeout_ms
        self.max_requests = max_requests
        self.headless = headless
        self.catalog = OpsCatalog.load(ops_cache)
        self.fetch_log: list[dict[str, Any]] = []
        self._pw = self._browser = self._ctx = self._page = None
        self._session: _Session | None = None
        self._last_request = 0.0
        self._requests = 0

    # ---- lifecycle ---------------------------------------------------------
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        for obj in (self._page, self._ctx, self._browser):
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
        self._pw = self._browser = self._ctx = self._page = None
        self._session = None

    def capabilities(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "auth": "none (logged-out browser page; tokens issued by threads.com to that page)",
            "get_profile": {"supported": True, "notes": "From the bootstrap page's SSR JSON."},
            "get_user_posts": {"supported": True, "pagination": True, "page_size": PAGE_SIZE},
            "get_user_authored_replies": {"supported": True, "pagination": True, "page_size": PAGE_SIZE,
                                          "notes": "Each item is [parent, reply]; root body only if it is the parent."},
            "get_post": {"supported": False, "notes": "Use public_web."},
            "get_post_replies": {"supported": False, "notes": "Logged-out GraphQL returns null for post replies."},
            "rate_limit": f">= {self.min_interval}s (+0-{self.jitter}s jitter) between requests; "
                          f"budget {self.max_requests}/run; abort on 401/403/429",
            "fragility": "doc_ids rotate every few weeks; auto re-harvested from bundles on 'execution error'.",
        }

    # ---- browser / bootstrap -------------------------------------------------
    def _throttle(self):
        if self._requests >= self.max_requests:
            raise BudgetExhausted(f"request budget exhausted ({self.max_requests})")
        wait = self.min_interval + random.uniform(0, self.jitter) - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._requests += 1
        self._last_request = time.monotonic()

    def _bootstrap(self, username: str) -> _Session:
        if self._session and self._session.username == username:
            return self._session
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=self.headless)
        if self._ctx is not None:
            self._ctx.close()  # fresh cookies per account
        self._ctx = self._browser.new_context()
        self._page = self._ctx.new_page()
        self._script_urls: list[str] = []
        self._page.on("response", lambda r: self._script_urls.append(r.url)
                      if r.request.resource_type == "script" else None)
        url = f"{BASE}/@{username}/replies"
        html, ssr, status = self._open(url)
        lsd = LSD_RE.search(html)
        cookies = {c["name"]: c["value"] for c in self._ctx.cookies()}
        user_id = _find_user_id([decode_script(s) for s in ssr], username)
        missing = [k for k, v in (("lsd", lsd), ("csrftoken", cookies.get("csrftoken")), ("user id", user_id)) if not v]
        if missing:
            raise SchemaDriftError(f"bootstrap page {url} (HTTP {status}) lacks: {', '.join(missing)}")
        self._session = _Session(username, user_id, lsd.group(1), cookies["csrftoken"], self._script_urls, ssr)
        return self._session

    def _open(self, url: str) -> tuple[str, list[str], int | None]:
        """Navigate the (single) page like a visitor would -> (html, data-sjs scripts, HTTP status)."""
        self._throttle()
        t0 = time.monotonic()
        for attempt in range(NET_RETRIES + 1):
            try:
                resp = self._page.goto(url, wait_until="load", timeout=self.timeout_ms)
                break
            except Exception as e:  # noqa: BLE001  (playwright.Error / TimeoutError)
                # A DNS hiccup or dropped connection is not a block: wait and try again (lab DNS is flaky).
                if attempt >= NET_RETRIES or not any(m in str(e) for m in TRANSIENT_NET):
                    raise
                log.warning("page open failed (%s); retry %d/%d", str(e).splitlines()[0][:120], attempt + 1, NET_RETRIES)
                time.sleep(5 * (attempt + 1))
        status = resp.status if resp else None
        self.fetch_log.append({"url": url, "status": status, "seconds": round(time.monotonic() - t0, 2)})
        if status in (401, 403, 429):
            raise BlockedError(status, url, "")
        try:
            self._page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:  # noqa: BLE001
            pass
        return (self._page.content(),
                self._page.eval_on_selector_all(SCRIPT_SEL, "els => els.map(e => e.textContent)"), status)

    def _harvest(self, need: str) -> None:
        """Refresh the catalogue from the bundles this browser context loaded (static CDN files).

        Each profile tab ships its query in its own bundle, so when ``need`` is not among the
        bundles loaded so far, open that tab once and harvest again."""
        assert self._session and self._ctx
        fresh, done = OpsCatalog(), set()

        def read_new_bundles():
            for u in list(self._session.script_urls):
                if u in done:
                    continue
                done.add(u)
                try:
                    fresh.absorb(harvest(self._ctx.request.get(u, timeout=self.timeout_ms).text()))
                except Exception as e:  # noqa: BLE001
                    log.debug("bundle fetch failed %s: %r", u, e)

        read_new_bundles()
        if need not in fresh:
            html, _, _ = self._open(f"{BASE}/@{self._session.username}{TAB_PATHS[need]}")
            lsd = LSD_RE.search(html)
            if lsd:
                self._session.lsd = lsd.group(1)
            read_new_bundles()
        found = USED_QUERIES & set(fresh.ops)
        log.info("harvested %d ops from %d bundles (%s)", len(fresh.ops), len(done), sorted(found))
        for n in found:
            old = self.catalog.get(n)
            if old and old.doc_id != fresh.ops[n].doc_id:
                log.warning("doc_id rotated for %s: %s -> %s", n, old.doc_id, fresh.ops[n].doc_id)
            self.catalog.ops[n] = fresh.ops[n]
        self.catalog.harvested_at = fresh.harvested_at
        self.catalog.save(self.ops_cache, only=USED_QUERIES)
        if need not in fresh:
            raise SchemaDriftError(f"{need} not found in the bundles of its profile tab")

    # ---- GraphQL -------------------------------------------------------------
    def _post(self, name: str, variables: dict[str, Any]) -> tuple[int, dict]:
        s, op = self._session, self.catalog.ops[name]
        form = {"lsd": s.lsd, "doc_id": op.doc_id,
                "variables": json.dumps(self.catalog.variables(name, **variables), separators=(",", ":")),
                "fb_api_req_friendly_name": name, "fb_api_caller_class": "RelayModern",
                "server_timestamps": "true", "__a": "1", "__comet_req": "29", "__user": "0", "av": "0"}
        headers = {"x-fb-friendly-name": name, "x-csrftoken": s.csrftoken, "x-fb-lsd": s.lsd,
                   "x-ig-app-id": APP_ID, "x-asbd-id": ASBD_ID, "x-logged-out-threads-migrated-request": "true"}
        self._throttle()
        t0 = time.monotonic()
        res = self._page.evaluate(_FETCH_JS, {"form": form, "headers": headers})
        status, text = res["status"], res["text"] or ""
        self.fetch_log.append({"query": name, "after": bool(variables.get("after")), "status": status,
                               "seconds": round(time.monotonic() - t0, 2), "bytes": len(text)})
        if status in (401, 403, 429):
            raise BlockedError(status, f"graphql:{name}", text)
        head = text.split("\n", 1)[0].strip()
        if not head.startswith("{"):
            raise BlockedError(status, f"graphql:{name}", "non-JSON body: " + text[:200])
        return status, json.loads(head)

    def _graphql(self, name: str, variables: dict[str, Any]) -> tuple[int, dict]:
        status, payload = self._post(name, variables)
        errors = payload.get("errors") or []
        if payload.get("data") is None and any("execution error" in str(e.get("message")) for e in errors):
            # Stale doc_id / provider list (or, on a cursor page, an undecodable cursor). Re-harvest once.
            log.warning("%s: execution error; re-harvesting doc_ids", name)
            self._harvest(name)
            status, payload = self._post(name, variables)
            errors = payload.get("errors") or []
            if payload.get("data") is None:
                raise SchemaDriftError(f"{name} still fails after re-harvest: {json.dumps(errors)[:300]}")
        if payload.get("data") is None:
            raise SchemaDriftError(f"{name}: no data: {json.dumps(errors)[:300]}")
        return status, payload

    def _tab(self, kind: str, name: str, username: str, cursor: str | None) -> tuple[int, ParseResult, str | None]:
        username = validate_username(username)
        s = self._bootstrap(username)
        if name not in self.catalog:
            self._harvest(name)
        variables = {"userID": s.user_id, "after": cursor, "before": None, "first": PAGE_SIZE, "last": None,
                     "allow_page_info_for_lox_user": True}
        status, payload = self._graphql(name, variables)
        raw_ref = None
        if self.raw_writer:
            raw_ref = self.raw_writer(kind, username, {
                "query": name, "doc_id": self.catalog.ops[name].doc_id, "after": cursor,
                "http_status": status, "fetched_at": utcnow_iso(), "response": payload})
        res = parse_objects([payload["data"]], provider=self.name, raw_ref=raw_ref, focus_username=username)
        if res.page_info is None:
            # Never read "no page_info" as "last page": that would end a backfill / advance a checkpoint.
            raise SchemaDriftError(f"{name}: response has no page_info")
        return status, res, raw_ref

    @staticmethod
    def _paginated(status: int, res: ParseResult, items: list, raw_ref: str | None) -> PaginatedResult:
        pi = res.page_info or {}
        more = bool(pi.get("has_next_page") and pi.get("end_cursor"))
        return PaginatedResult(
            items=items, next_cursor=pi.get("end_cursor") if more else None, has_more=more,
            completeness=Completeness(complete=not more, visible_limit_hit=False,
                                      reason="more pages available (follow next_cursor)" if more else None),
            http_status=status, raw_ref=raw_ref)

    # ---- public API ----------------------------------------------------------
    def get_profile(self, username: str) -> Profile | None:
        username = validate_username(username)
        s = self._bootstrap(username)
        res = parse_scripts(s.ssr, f"{BASE}/@{username}", provider=self.name, focus_username=username)
        return res.profile

    def get_user_posts(self, username: str, cursor: str | None = None) -> PaginatedResult[Post]:
        status, res, raw_ref = self._tab("posts", POSTS_Q, username, cursor)
        items = [p for p in res.posts if (p.author.username or "").lower() == username.lower()]
        return self._paginated(status, res, items, raw_ref)

    def get_user_authored_replies(self, username: str, cursor: str | None = None) -> PaginatedResult[ReplyContext]:
        status, res, raw_ref = self._tab("replies", REPLIES_Q, username, cursor)
        return self._paginated(status, res, res.reply_contexts, raw_ref)

    def get_post(self, url_or_code: str) -> Post | None:
        raise NotSupported("graphql_web does not fetch single posts; use public_web")

    def get_post_replies(self, url_or_code: str, cursor: str | None = None) -> PaginatedResult[Post]:
        raise NotSupported("logged-out GraphQL returns null for post replies; use public_web")
