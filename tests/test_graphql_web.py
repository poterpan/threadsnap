import json
from pathlib import Path

from threadsnap.providers.graphql_web.ops import PROVIDERS_TRUE, OpsCatalog, harvest
from threadsnap.providers.graphql_web.provider import LoggedOutGraphQLProvider, _find_user_id
from threadsnap.providers.public_web.parser import parse_scripts

FIX = Path(__file__).parent / "fixtures" / "graphql_replies.json"

BUNDLE_A = (
    '__d("BarcelonaProfileRepliesTabRefetchableDirectQuery_threadsRelayOperation",[],'
    '(function(a,b,c,d,e,f){e.exports="111"}),null);\n'
    '__d("OtherQuery_threadsRelayOperation",[],(function(a,b,c,d,e,f){e.exports="222"}),null);'
)
BUNDLE_B = (
    '__d("BarcelonaProfileRepliesTabRefetchableDirectQuery.threads.graphql",'
    '["BarcelonaIsLoggedOut.relayprovider","BarcelonaHasMusic.relayprovider","BarcelonaIsCrawler.relayprovider"],'
    '(function(a,b,c,d,e,f){}),null);'
)


def test_harvest_parses_doc_id_and_provider_deps():
    a, b = harvest(BUNDLE_A), harvest(BUNDLE_B)
    assert a["BarcelonaProfileRepliesTabRefetchableDirectQuery"] == {"doc_id": "111"}
    assert a["OtherQuery"] == {"doc_id": "222"}
    assert b["BarcelonaProfileRepliesTabRefetchableDirectQuery"]["providers"] == [
        "BarcelonaIsLoggedOut", "BarcelonaHasMusic", "BarcelonaIsCrawler"]


def test_catalog_joins_halves_from_different_bundles_and_builds_variables():
    cat = OpsCatalog()
    cat.absorb(harvest(BUNDLE_A))
    assert "BarcelonaProfileRepliesTabRefetchableDirectQuery" not in cat  # providers still unknown
    cat.absorb(harvest(BUNDLE_B))
    q = "BarcelonaProfileRepliesTabRefetchableDirectQuery"
    assert cat.get(q).doc_id == "111"
    v = cat.variables(q, userID="9", after=None)
    assert v["userID"] == "9" and v["after"] is None
    assert v["__relay_internal__pv__BarcelonaIsLoggedOutrelayprovider"] is True
    assert v["__relay_internal__pv__BarcelonaHasMusicrelayprovider"] is True
    assert v["__relay_internal__pv__BarcelonaIsCrawlerrelayprovider"] is False  # never claim to be a crawler
    assert "BarcelonaIsCrawler" not in PROVIDERS_TRUE and "BarcelonaIsLoggedIn" not in PROVIDERS_TRUE


def test_catalog_roundtrip_and_corrupt_cache(tmp_path):
    cat = OpsCatalog()
    cat.absorb({"A": {"doc_id": "1", "providers": ["X"]}, "B": {"doc_id": "2", "providers": []}})
    p = tmp_path / "ops.json"
    cat.save(p, only={"A"})
    back = OpsCatalog.load(p)
    assert set(back.ops) == {"A"} and back.get("A").providers == ["X"] and back.harvested_at
    p.write_text("{not json")
    assert OpsCatalog.load(p).ops == {}
    assert OpsCatalog.load(tmp_path / "missing.json").ops == {}


def test_graphql_replies_fixture_yields_paired_contexts():
    d = json.loads(FIX.read_text())
    res = parse_scripts(d["scripts"], d["source_url"], provider="graphql_web")
    assert len(res.reply_contexts) == 4
    assert res.page_info == {"end_cursor": "CURSOR_PLACEHOLDER", "has_next_page": True}
    for c in res.reply_contexts:
        assert c.reply.author.username == "zeke_6973" and c.reply.type == "reply"
        assert c.parent is not None and c.reply.relations.parent_post_id == c.parent.id
        assert c.parent.author.username != "zeke_6973"
    # a reply that also quotes another post is still a reply (it used to be dropped as "quote")
    quoting = [c for c in res.reply_contexts if c.reply.relations.quoted_post_id]
    assert len(quoting) == 1


def test_paginated_semantics():
    from threadsnap.providers.public_web.parser import ParseResult

    more = LoggedOutGraphQLProvider._paginated(200, ParseResult(page_info={"end_cursor": "c", "has_next_page": True}), [], None)
    assert more.has_more and more.next_cursor == "c" and not more.completeness.complete
    last = LoggedOutGraphQLProvider._paginated(200, ParseResult(page_info={"end_cursor": None, "has_next_page": False}), [], None)
    assert not last.has_more and last.next_cursor is None and last.completeness.complete


def test_find_user_id_in_nested_ssr():
    objs = [{"a": [{"user": {"username": "someone", "pk": "1"}}, {"x": {"username": "target", "pk": "42"}}]}]
    assert _find_user_id(objs, "target") == "42"
    assert _find_user_id(objs, "nobody") is None


def test_capabilities_declare_pagination():
    caps = LoggedOutGraphQLProvider().capabilities()
    assert caps["get_user_authored_replies"]["pagination"] is True
    assert caps["get_post_replies"]["supported"] is False


def test_missing_page_info_is_drift_not_end(monkeypatch):
    import pytest

    from threadsnap.core.provider import SchemaDriftError
    from threadsnap.providers.graphql_web import provider as gp

    prov = LoggedOutGraphQLProvider()
    prov.catalog.absorb({gp.REPLIES_Q: {"doc_id": "1", "providers": []}})
    monkeypatch.setattr(prov, "_bootstrap", lambda u: gp._Session(u, "1", "l", "c", [], []))
    d = json.loads(FIX.read_text())
    payload = json.loads(d["scripts"][0])

    def strip(o):
        if isinstance(o, dict):
            o.pop("page_info", None)
            for v in o.values():
                strip(v)
        elif isinstance(o, list):
            for v in o:
                strip(v)
    strip(payload)
    monkeypatch.setattr(prov, "_graphql", lambda name, variables: (200, payload))
    with pytest.raises(SchemaDriftError):
        prov.get_user_authored_replies("zeke_6973")


def test_public_web_never_hands_out_a_cursor():
    from threadsnap.providers.public_web.browser import PageCapture, PublicWebBrowserProvider
    from threadsnap.providers.public_web.parser import ParseResult

    out = PublicWebBrowserProvider()._paginated(PageCapture(url="u", status=200, scripts=["{}"], wall=True),
                                                ParseResult(page_info={"end_cursor": "c", "has_next_page": True}),
                                                [], None, None)
    assert out.next_cursor is None and out.has_more


def test_page_open_retries_transient_network_errors(monkeypatch):
    from threadsnap.providers.graphql_web import provider as gp

    prov = LoggedOutGraphQLProvider()
    calls = {"n": 0}

    class Page:
        def goto(self, url, **k):
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("net::ERR_NAME_NOT_RESOLVED at https://www.threads.com/")
            return type("R", (), {"status": 200})()

        def wait_for_load_state(self, *a, **k):
            pass

        def content(self):
            return "<html></html>"

        def eval_on_selector_all(self, *a):
            return []

    prov._page = Page()
    monkeypatch.setattr(gp.time, "sleep", lambda s: None)
    monkeypatch.setattr(prov, "_throttle", lambda: None)
    html, scripts, status = prov._open("https://www.threads.com/@x")
    assert status == 200 and calls["n"] == 3
    calls["n"] = -10  # a non-network error is not retried
    Page.goto = lambda self, url, **k: (_ for _ in ()).throw(ValueError("boom"))
    import pytest
    with pytest.raises(ValueError):
        prov._open("https://www.threads.com/@x")
