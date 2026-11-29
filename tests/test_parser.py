import json

from threadsnap.providers.public_web.parser import decode_script, is_post_shape, parse_scripts

T = "zeke_6973"


def test_profile_posts_and_self_threads(parsed):
    r = parsed("profile_posts")
    assert len(r.posts) == 8  # real capture holds 8 post objects (4 threads)
    by = {p.id: p for p in r.posts}
    assert all(p.author.username == T for p in r.posts)
    assert r.page_info and r.page_info["has_next_page"] is True and r.page_info["end_cursor"]
    # 3-item self thread: 4038335815254920283 <- ...3011972 <- ...0354997
    a, b, c = "4038335815254920283", "4038363729967011972", "4038363915120354997"
    assert by[a].type == "post" and by[a].relations.parent_post_id is None
    assert by[b].type == "reply" and by[b].relations.parent_post_id == a
    assert by[c].relations.parent_post_id == b
    assert by[b].relations.root_post_id == a and by[c].relations.root_post_id == a
    assert by[c].relations.root_author_username == T and by[c].relations.parent_author_username == T
    # carousel children are not posts
    assert len(by["4038700728169027975"].media) == 7
    assert by[a].url == f"https://www.threads.com/@{T}/post/{by[a].shortcode}"
    assert by[a].created_at.endswith("Z") and by[a].metrics is not None
    assert all(p.content_hash.startswith("sha256:") for p in r.posts)


def test_authored_replies_contexts(parsed):
    r = parsed("profile_replies")
    assert len(r.reply_contexts) == 4
    for c in r.reply_contexts:
        assert c.reply.author.username == T and c.reply.type == "reply"
        assert c.parent is not None and c.parent.author.username != T
        assert c.parent.id == c.reply.relations.parent_post_id
        assert c.root_author_username  # from root_post_author even when root body is absent
        assert c.root is None  # root post not present in capture: not guessed
        assert c.reply.relations.root_post_id is None


def test_post_page_scans_all_scripts(parsed):
    r = parsed("post_DgMWOoQoFmH")
    assert len(r.posts) == 5 and r.reply_contexts == []
    assert all(p.type == "post" for p in r.posts)


def test_dedupe_and_double_encoding(fx):
    d = fx("profile_replies")
    s = d["scripts"][0]
    r = parse_scripts([s, json.dumps(s), s], d["source_url"])  # same data thrice, one double-encoded
    assert len(r.posts) == 8 and len(r.reply_contexts) == 4


def test_shape_rejects_carousel_child_and_garbage():
    assert not is_post_shape({"pk": "1", "code": "x", "user": {"username": "u"}, "text_post_app_info": None})
    assert not is_post_shape({"pk": "1"})
    assert decode_script("not json") is None


def _post(pk, uname, **tpa):
    return {"pk": pk, "code": "C" + pk, "user": {"username": uname, "pk": "u" + uname}, "caption": {"text": "t" + pk},
            "taken_at": 1700000000, "text_post_app_info": {"is_reply": bool(tpa.get("reply_to_author")), **tpa}}


def test_fallback_parent_from_previous_thread_item():
    a = _post("1", "alice")
    b = _post("2", "bob", reply_to_author={"username": "alice"})  # no reply_to_post_id
    c = _post("3", "alice", reply_to_author={"username": "alice"})  # author mismatch with prev (bob) -> no fallback
    obj = {"edges": [{"node": {"thread_items": [{"post": a}, {"post": b}, {"post": c}]}}]}
    r = parse_scripts([json.dumps(obj)], "https://www.threads.com/@bob")
    by = {p.id: p for p in r.posts}
    assert by["2"].relations.parent_post_id == "1"
    assert by["3"].relations.parent_post_id is None
    assert [c.reply.id for c in r.reply_contexts] == ["2"]


def test_quote_repost_and_profile():
    q = _post("5", "alice")
    q["text_post_app_info"]["share_info"] = {"quoted_post": _post("4", "bob"), "reposted_post": None}
    rp = _post("6", "alice")
    rp["text_post_app_info"]["share_info"] = {"quoted_post": None, "reposted_post": _post("7", "carol")}
    prof = {"username": "alice", "pk": "9", "follower_count": 12, "biography": "hi", "full_name": "Al"}
    r = parse_scripts([json.dumps({"x": [q, rp, prof]})], None)
    by = {p.id: p for p in r.posts}
    assert by["5"].type == "quote" and by["5"].relations.quoted_post_id == "4"
    assert by["6"].type == "repost" and by["6"].relations.reposted_post_id == "7"
    assert {"4", "7"} <= set(by)
    assert r.profile.followers == 12 and r.profile.bio == "hi" and r.profile.display_name == "Al"


def test_content_hash_ignores_query_string():
    a = _post("1", "alice"); b = _post("1", "alice")
    a["image_versions2"] = {"candidates": [{"url": "https://cdn/x.jpg?sig=1", "width": 10, "height": 10}]}
    b["image_versions2"] = {"candidates": [{"url": "https://cdn/x.jpg?sig=2", "width": 10, "height": 10}]}
    ra = parse_scripts([json.dumps(a)], None).posts[0]
    rb = parse_scripts([json.dumps(b)], None).posts[0]
    assert ra.content_hash == rb.content_hash


def test_carousel_children_with_user_are_not_posts():
    child = {"pk": "99", "code": "child", "user": {"username": "alice"}, "text_post_app_info": {}}
    post = _post("1", "alice")
    post["carousel_media"] = [child]
    r = parse_scripts([json.dumps({"a": post})], None)
    assert [p.id for p in r.posts] == ["1"]
