#!/usr/bin/env python3
"""De-identify raw data-sjs captures (.raw/*.txt) into committed test fixtures.

Usage: uv run python scripts/sanitize_fixture.py [RAW_DIR] [OUT_DIR] [--target USERNAME]

* keeps only subtrees containing post-shaped objects (plus page_info / profile objects),
  preserving the key path so the parser works unchanged;
* the target becomes user_0 and every other user a consistent alias (user_1 ...), including @mentions
  in free text, permalinks, ids and display names;
* every non-threads.com URL becomes https://example.invalid/...;
* tracking tokens are dropped.
Output: {"source_url": ..., "scripts": ["<json text>", ...]}
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

TARGET = "user_0"  # what the collected account is renamed to in the fixtures
DROP_KEYS = {"logging_info_token", "organic_tracking_token", "interop_messaging_user_fbid"}
SOURCES = {
    "profile_posts": "https://www.threads.com/@{t}",
    "profile_replies": "https://www.threads.com/@{t}/replies",
    "post_DgMWOoQoFmH": "https://www.threads.com/@{t}/post/DgMWOoQoFmH",
    # logged-out GraphQL replies-tab response (graphql_web provider), trimmed to 4 edges
    "graphql_replies": "https://www.threads.com/@{t}/replies",
}
THREADS_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
LONG_DIGITS = re.compile(r"(?<!\d)\d{10,}(?!\d)")
MENTION = re.compile(r"@([A-Za-z0-9._]{2,30})")


def decode(text: str):
    o = json.loads(text)
    while isinstance(o, str):
        o = json.loads(o)
    return o


def is_post(o) -> bool:
    return (isinstance(o, dict) and o.get("pk") and o.get("code") and isinstance(o.get("user"), dict)
            and o["user"].get("username") and isinstance(o.get("text_post_app_info"), dict))


def is_profile(o) -> bool:
    return isinstance(o, dict) and isinstance(o.get("username"), str) and "follower_count" in o and "code" not in o


def prune(o):
    """Return pruned copy keeping only paths to posts/page_info/profile, else _EMPTY."""
    if is_post(o) or is_profile(o):
        return o
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k == "page_info" and isinstance(v, dict):
                out[k] = v
                continue
            r = prune(v)
            if r is not _EMPTY:
                out[k] = r
        return out if out else _EMPTY
    if isinstance(o, list):
        out = [r for r in (prune(v) for v in o) if r is not _EMPTY]
        return out if out else _EMPTY
    return _EMPTY


_EMPTY = object()


def collect_people(o, users: dict[str, str], names: set[str], ids: set[str]):
    if isinstance(o, dict):
        u = o.get("username")
        if isinstance(u, str):
            users.setdefault(u, "")
            for k in ("pk", "id"):
                if isinstance(o.get(k), str) and o[k].isdigit():
                    ids.add(o[k])
            if o.get("full_name"):
                names.add(o["full_name"])
        for v in o.values():
            collect_people(v, users, names, ids)
    elif isinstance(o, list):
        for v in o:
            collect_people(v, users, names, ids)
    elif isinstance(o, str):
        for m in MENTION.findall(o):
            users.setdefault(m, "")


def scrub(o):
    if isinstance(o, dict):
        return {k: scrub(v) for k, v in o.items() if k not in DROP_KEYS and v is not None}
    if isinstance(o, list):
        return [scrub(v) for v in o]
    return o


def url_alias(m: re.Match) -> str:
    url = m.group(0)
    host = re.match(r"https?://([^/\\\"]+)", url).group(1).lower()
    host = host.split(":")[0]
    if host in THREADS_HOSTS or host.endswith(".threads.com"):
        return url
    h = hashlib.sha1(re.split(r"[?]", url)[0].encode()).hexdigest()[:12]
    return f"https://example.invalid/{h}"


def iter_posts(o):
    """Yield every post-shaped dict (not descending into carousel_media), nested ones included."""
    if is_post(o):
        yield o
    if isinstance(o, dict):
        for k, v in o.items():
            if k != "carousel_media":
                yield from iter_posts(v)
    elif isinstance(o, list):
        for v in o:
            yield from iter_posts(v)


def _digits_in(o, acc: set):
    if isinstance(o, dict):
        for v in o.values():
            _digits_in(v, acc)
    elif isinstance(o, list):
        for v in o:
            _digits_in(v, acc)
    elif isinstance(o, str):
        acc.update(LONG_DIGITS.findall(o))


def _codes_in(o, acc: set):
    if isinstance(o, dict):
        if isinstance(o.get("code"), str) and o.get("pk"):
            acc.add(o["code"])
        for v in o.values():
            _codes_in(v, acc)
    elif isinstance(o, list):
        for v in o:
            _codes_in(v, acc)


def collect_post_ids(objs: list, target: str) -> tuple[set, set]:
    """-> (foreign long-digit ids, foreign shortcodes) belonging to non-target posts."""
    digits: set[str] = set()
    codes: set[str] = set()
    keep: set[str] = set()  # ids that belong to target-authored posts
    for o in objs:
        for p in iter_posts(o):
            if p["user"]["username"] == target:
                for k in ("pk", "id", "fbid", "strong_id__"):
                    if isinstance(p.get(k), str):
                        keep.update(LONG_DIGITS.findall(p[k]))
            else:
                _digits_in(p, digits)
                _codes_in(p, codes)
            tpa = p.get("text_post_app_info") or {}
            if tpa.get("reply_to_post_id"):
                digits.add(str(tpa["reply_to_post_id"]))
    for o in objs:  # target's code stays; drop any foreign code that equals a target code
        for p in iter_posts(o):
            if p["user"]["username"] == target:
                codes.discard(p["code"])
    return digits - keep, codes


def redact_foreign_text(o, target: str, alias: dict[str, str]):
    """In place: replace caption / fragment text of non-target posts with a placeholder."""
    for p in iter_posts(o):
        u = p["user"]["username"]
        if u == target:
            continue
        ph = f"[{alias.get(u, 'user_x')} 的文字]"
        if isinstance(p.get("caption"), dict) and p["caption"].get("text") is not None:
            p["caption"]["text"] = ph
        tpa = p["text_post_app_info"]
        frags = (tpa.get("text_fragments") or {}).get("fragments")
        if isinstance(frags, list):
            tpa["text_fragments"]["fragments"] = [
                {"fragment_type": "plaintext", "plaintext": ph}] if frags else []
        for k in ("accessibility_caption", "link_preview_attachment", "link_preview_response"):
            p.pop(k, None)
            tpa.pop(k, None)


def sanitize(objs: list, target: str) -> list:
    users: dict[str, str] = {}
    names: set[str] = set()
    ids: set[str] = set()
    for o in objs:
        collect_people(o, users, names, ids)
    users.pop(target, None)
    target_ids = set()
    for o in objs:
        _find_target_ids(o, target, target_ids)
    ids -= target_ids
    ordered = sorted(users)
    alias = {u: f"user_{i}" for i, u in enumerate(ordered, 1)}
    id_alias = {i: str(9_000_000_000 + n) for n, i in enumerate(sorted(ids), 1)}
    name_alias = {n: f"User Name {i}" for i, n in enumerate(sorted(names), 1)}
    foreign_digits, foreign_codes = collect_post_ids(objs, target)
    digit_alias = {d: str(8_000_000_000_000_000_000 + n) for n, d in enumerate(sorted(foreign_digits), 1)}
    code_alias = {c: f"FAKE{n:04d}" for n, c in enumerate(sorted(foreign_codes), 1)}
    out = []
    for o in objs:
        redact_foreign_text(o, target, alias)
        s = json.dumps(scrub(o), ensure_ascii=False)
        # URLs first (CDN / external), then people.
        s = re.sub(r"https?://[^\s\"\\]+", url_alias, s)
        for n in sorted(name_alias, key=len, reverse=True):
            if len(n) >= 2:
                s = s.replace(json.dumps(n, ensure_ascii=False)[1:-1], name_alias[n])
        for u in sorted(alias, key=len, reverse=True):
            s = re.sub(rf"(?<![A-Za-z0-9._]){re.escape(u)}(?![A-Za-z0-9._])", alias[u], s, flags=re.I)
        for i, a in {**id_alias, **digit_alias}.items():
            s = re.sub(rf"(?<!\d){i}(?!\d)", a, s)
        for c, a in code_alias.items():
            s = re.sub(rf"(?<![A-Za-z0-9_-]){re.escape(c)}(?![A-Za-z0-9_-])", a, s)
        out.append(s)
    return out


def _find_target_ids(o, target, acc):
    if isinstance(o, dict):
        if o.get("username") == target:
            for k in ("pk", "id"):
                if isinstance(o.get(k), str):
                    acc.add(o[k])
        for v in o.values():
            _find_target_ids(v, target, acc)
    elif isinstance(o, list):
        for v in o:
            _find_target_ids(v, target, acc)


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    target = TARGET
    if "--target" not in argv:
        print("usage: sanitize_fixture.py [RAW_DIR] [OUT_DIR] --target USERNAME", file=sys.stderr)
        return 2
    if "--target" in argv:
        target = argv[argv.index("--target") + 1]
        args = [a for a in args if a != target]
    raw = Path(args[0]) if args else Path(".raw")
    out = Path(args[1]) if len(args) > 1 else Path("tests/fixtures")
    out.mkdir(parents=True, exist_ok=True)
    for name, url in SOURCES.items():
        src = raw / f"{name}.txt"
        if not src.exists():
            print(f"skip {src}", file=sys.stderr)
            continue
        pruned = prune(decode(src.read_text()))
        scripts = sanitize([pruned], target)
        # the collected account is anonymized too (user_0), like everyone else
        text = json.dumps({"source_url": url.format(t=target), "scripts": scripts}, ensure_ascii=False, indent=1) + "\n"
        (out / f"{name}.json").write_text(text.replace(target, TARGET))
        print(f"wrote {out / (name + '.json')}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
