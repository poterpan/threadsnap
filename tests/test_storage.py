import json
import os
from unittest import mock

import pytest

from threadsnap.core.models import Author, Completeness, Media, Metrics, PaginatedResult, Post, Source
from threadsnap.storage import fs
from threadsnap.storage.fs import FileStore
from threadsnap.sync import sync_user


def mk(i="1", text="hello", likes=1, created="2026-01-01T00:00:00Z"):
    return Post(id=i, shortcode="C" + i, author=Author(id="9", username="u"), text=text, created_at=created,
                metrics=Metrics(likes=likes), source=Source(provider="t")).finalize()


def test_upsert_idempotent(tmp_path):
    s = FileStore(tmp_path)
    r1 = s.upsert_posts([mk("1"), mk("2")], now="T1")
    assert len(r1.new) == 2
    before = s.load_posts()
    r2 = s.upsert_posts([mk("1"), mk("2")], now="T2")
    assert r2.new == [] and r2.changed_text == [] and r2.changed_metrics == [] and r2.unchanged == 2
    after = s.load_posts()
    assert after["1"]["first_seen_at"] == "T1" and after["1"]["last_seen_at"] == "T2"
    assert {k: v for k, v in before["1"].items() if k != "last_seen_at"} == {k: v for k, v in after["1"].items() if k != "last_seen_at"}
    assert len((tmp_path / "normalized/posts.jsonl").read_text().splitlines()) == 2


def test_text_vs_metrics_changes_separate(tmp_path):
    s = FileStore(tmp_path)
    s.upsert_posts([mk("1")], now="T1")
    r = s.upsert_posts([mk("1", likes=50)], now="T2")
    assert r.changed_metrics and not r.changed_text and r.delta == []
    rec = s.load_posts()["1"]
    assert rec["metrics_changed_at"] == "T2" and rec["content_changed_at"] is None
    r = s.upsert_posts([mk("1", text="edited", likes=50)], now="T3")
    assert r.changed_text and not r.changed_metrics and len(r.delta) == 1
    rec = s.load_posts()["1"]
    assert rec["text"] == "edited" and rec["content_changed_at"] == "T3" and rec["first_seen_at"] == "T1"


def test_missing_values_do_not_erase_and_no_deletion(tmp_path):
    s = FileStore(tmp_path)
    s.upsert_posts([mk("1"), mk("2")], now="T1")
    p = mk("1"); p.metrics = None
    s.upsert_posts([p], now="T2")  # post 2 not seen: must stay
    recs = s.load_posts()
    assert set(recs) == {"1", "2"} and recs["1"]["metrics"]["likes"] == 1
    assert "deleted" not in recs["2"]


def test_media_query_string_does_not_flag_change(tmp_path):
    a = mk("1"); a.media = [Media(type="image", url="https://x/a.jpg?s=1")]; a.finalize()
    b = mk("1"); b.media = [Media(type="image", url="https://x/a.jpg?s=2")]; b.finalize()
    s = FileStore(tmp_path)
    s.upsert_posts([a])
    assert s.upsert_posts([b]).changed_text == []


def test_atomic_write_keeps_old_file_on_failure(tmp_path):
    s = FileStore(tmp_path)
    s.upsert_posts([mk("1")])
    path = tmp_path / "normalized/posts.jsonl"
    old = path.read_bytes()
    with mock.patch.object(fs.os, "replace", side_effect=OSError("boom")):
        with pytest.raises(OSError):
            s.upsert_posts([mk("2")])
    assert path.read_bytes() == old
    assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]


def test_raw_path_layout(tmp_path):
    ref = FileStore(tmp_path).write_raw("RUN1", "posts", "some user/x", {"a": 1})
    import re
    assert re.fullmatch(r"raw/\d{4}-\d\d-\d\d/RUN1/posts_some_user_x\.json\.gz", ref)
    import gzip
    assert json.loads(gzip.decompress((tmp_path / ref).read_bytes())) == {"a": 1}


class FakeProvider:
    name = "fake"

    def __init__(self, posts):
        self.posts = posts

    def get_user_posts(self, username, cursor=None):
        return PaginatedResult(items=self.posts, completeness=Completeness(), http_status=200)

    def get_user_authored_replies(self, username, cursor=None):
        return PaginatedResult(items=[], completeness=Completeness(), http_status=200)


def test_zero_protection(tmp_path):
    s = FileStore(tmp_path)
    r1 = sync_user(FakeProvider([mk("1"), mk("2")]), s, "u", ["posts"])
    assert not r1["suspicious"] and r1["kinds"]["posts"]["posts"]["new"] == 2
    cp_before = s.checkpoint_path("fake", "u", "posts").read_bytes()
    posts_before = (tmp_path / "normalized/posts.jsonl").read_bytes()
    r2 = sync_user(FakeProvider([]), s, "u", ["posts"])
    assert r2["suspicious"] and r2["kinds"]["posts"]["status"] == "suspicious_zero"
    assert s.checkpoint_path("fake", "u", "posts").read_bytes() == cp_before
    assert (tmp_path / "normalized/posts.jsonl").read_bytes() == posts_before


def test_zero_on_first_run_is_not_suspicious(tmp_path):
    assert not sync_user(FakeProvider([]), FileStore(tmp_path), "u", ["posts"])["suspicious"]


def test_checkpoint_content_and_delta(tmp_path):
    s = FileStore(tmp_path)
    sync_user(FakeProvider([mk("1", created="2026-01-02T00:00:00Z"), mk("2")]), s, "u", ["posts"])
    cp = s.load_checkpoint("fake", "u", "posts")
    assert cp["newest_created_at"] == "2026-01-02T00:00:00Z" and set(cp["seen_ids"]) == {"1", "2"}
    assert cp["last_counts"]["fetched"] == 2 and cp["last_success_at"]
    r = sync_user(FakeProvider([mk("1", created="2026-01-02T00:00:00Z"), mk("3")]), s, "u", ["posts"])
    assert [p["id"] for p in r["delta"]["posts"]] == ["3"]


def test_reply_contexts_upsert(tmp_path, parsed):
    s = FileStore(tmp_path)
    r = parsed("profile_replies")
    posts = [p for c in r.reply_contexts for p in (c.reply, c.parent)]
    s.upsert_posts(posts)
    a = s.upsert_reply_contexts(r.reply_contexts)
    assert len(a.new) == 4
    b = s.upsert_reply_contexts(r.reply_contexts)
    assert b.new == [] and b.changed_text == [] and b.unchanged == 4
    recs = s.load_reply_contexts()
    assert all(v["parent_id"] and v["root_author_username"] for v in recs.values())


def test_write_raw_never_overwrites_within_a_run(tmp_path):
    import gzip as _gz
    import json as _json

    from threadsnap.storage.fs import FileStore as _FS

    st = _FS(tmp_path)
    refs = [st.write_raw("run1", "replies", "someone", {"page": i}) for i in range(3)]
    assert len(set(refs)) == 3
    assert [_json.loads(_gz.decompress((tmp_path / r).read_bytes()))["page"] for r in refs] == [0, 1, 2]


def test_cdn_host_change_is_not_a_text_edit(tmp_path):
    from threadsnap.core.models import Author, Media, Post, Source
    from threadsnap.storage.fs import FileStore as _FS

    def mk(host):
        return Post(id="9", author=Author(username="u"), text="same text",
                    media=[Media(type="image", url=f"https://{host}.cdninstagram.com/v/t51/abc_123.jpg?x=1")],
                    source=Source(provider="t")).finalize()

    st = _FS(tmp_path)
    st.upsert_posts([mk("scontent-sea5-1")])
    r = st.upsert_posts([mk("scontent-tpe5-1")])
    assert not r.changed_text and r.unchanged == 1
    # legacy records hashed with the old rule are re-hashed, not reported as changed
    recs = st.load_posts()
    recs["9"]["content_hash"] = "sha256:legacy"
    st._save_jsonl("posts.jsonl", recs)
    assert not st.upsert_posts([mk("scontent-iad3-1")]).changed_text
