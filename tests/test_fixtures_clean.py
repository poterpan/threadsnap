import glob
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = sorted((ROOT / "tests" / "fixtures").glob("*.json"))
TARGET = "user_0"  # the collected account, anonymized like everyone else


def test_fixtures_exist():
    assert len(FIXTURES) >= 3


def test_only_target_and_aliases_appear_as_usernames():
    for f in FIXTURES:
        text = f.read_text(encoding="utf-8")
        names = set(re.findall(r'\\*"username\\*":\s*\\*"([^"\\]+)', text))
        assert names, f
        assert all(n == TARGET or re.fullmatch(r"user_\d+", n) for n in names), (f.name, names)
        stray = re.findall(r"@(?!user_\d)([A-Za-z0-9._]{3,})", re.sub(r"https://[^\s\"\\]+", "", text))
        assert not stray, (f.name, stray)
        assert "cdninstagram" not in text and "fbcdn" not in text
        assert "logging_info_token" not in text and "organic_tracking_token" not in text


def test_urls_are_threads_or_invalid():
    for f in FIXTURES:
        for u in re.findall(r"https?://([^/\s\"\\]+)", f.read_text(encoding="utf-8")):
            assert u.endswith("example.invalid") or u.endswith("threads.com"), (f.name, u)


def test_no_real_usernames_from_raw_capture():
    raws = glob.glob(str(ROOT / ".raw" / "*.txt"))
    if not raws:
        import pytest
        pytest.skip(".raw not present (CI)")
    real = set()
    for r in raws:
        real |= set(re.findall(r'"username\\*":\\*"([^"\\]+)', Path(r).read_text()))
    real.discard(TARGET)
    assert real, "expected to find usernames in raw capture"
    blob = "\n".join(f.read_text(encoding="utf-8") for f in FIXTURES).lower()
    leaked = [u for u in real if u.lower() in blob]
    assert not leaked, leaked


def _raw_foreign_posts():
    import pytest

    raws = glob.glob(str(ROOT / ".raw" / "*.txt"))
    if not raws:
        pytest.skip(".raw not present (CI)")
    found = []

    def dec(t):
        o = json.loads(t)
        while isinstance(o, str):
            o = json.loads(o)
        return o

    def walk(o):
        if isinstance(o, dict):
            u = o.get("user")
            if (o.get("pk") and o.get("code") and isinstance(u, dict) and u.get("username")
                    and isinstance(o.get("text_post_app_info"), dict) and u["username"] != TARGET):
                found.append(o)
            for k, v in o.items():
                if k != "carousel_media":
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    for r in raws:
        walk(dec(Path(r).read_text()))
    assert found
    return found


def test_no_foreign_post_codes_ids_or_text_from_raw():
    blob = "\n".join(f.read_text(encoding="utf-8") for f in FIXTURES)
    decoded = blob.replace("\\\\", "\\")
    posts = _raw_foreign_posts()
    for p in posts:
        assert p["code"] not in blob, "foreign shortcode leaked"
        assert str(p["pk"]) not in blob, "foreign pk leaked"
        assert str(p["id"]).split("_")[0] not in blob
        text = (p.get("caption") or {}).get("text") or ""
        if len(text.strip()) >= 4:
            assert text.strip()[:30] not in blob and text.strip()[:30] not in decoded, "foreign text leaked"
        tpa = p["text_post_app_info"]
        if tpa.get("reply_to_post_id"):
            assert str(tpa["reply_to_post_id"]) not in blob


def test_parent_links_survive_aliasing(fx):
    from threadsnap.providers.public_web.parser import parse_scripts

    d = fx("profile_replies")
    r = parse_scripts(d["scripts"], d["source_url"])
    assert len(r.reply_contexts) == 4
    assert all(c.parent and c.parent.id == c.reply.relations.parent_post_id for c in r.reply_contexts)
    assert all("FAKE" in (c.parent.shortcode or "") for c in r.reply_contexts)
