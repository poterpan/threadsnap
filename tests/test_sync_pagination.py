"""sync_user paging rules, with a fake provider serving a fixed newest-first history."""
from datetime import datetime, timedelta, timezone

from threadsnap.core.models import Author, Completeness, PaginatedResult, Post, ReplyContext, Source
from threadsnap.storage.fs import FileStore
from threadsnap.sync import sync_user

USER = "target"


def _post(i: int, author: str = USER, ptype: str = "reply", parent: str | None = None) -> Post:
    return Post(id=str(i), author=Author(username=author), text=f"t{i}", type=ptype,
                created_at=(datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                source=Source(provider="fake")).finalize()


class FakePaged:
    """history: newest-first reply ids; pages of `size`; cursor = index of next page start."""
    name = "fake"

    def __init__(self, history: list[int], size: int = 3, pinned: int | None = None):
        self.history, self.size, self.pinned, self.calls = history, size, pinned, []

    def _page(self, items_fn, cursor):
        self.calls.append(cursor)
        start = int(cursor or 0)
        chunk = self.history[start:start + self.size]
        nxt = start + self.size
        more = nxt < len(self.history)
        return PaginatedResult(items=[items_fn(i) for i in chunk], next_cursor=str(nxt) if more else None,
                               has_more=more, completeness=Completeness(complete=not more), http_status=200)

    def get_user_authored_replies(self, username, cursor=None):
        def ctx(i):
            parent = _post(100000 + i, author="other", ptype="post")
            r = _post(i, parent=parent.id)
            r.relations.parent_post_id = parent.id
            return ReplyContext(reply=r, parent=parent)
        return self._page(ctx, cursor)

    def get_user_posts(self, username, cursor=None):
        res = self._page(lambda i: _post(i, ptype="post"), cursor)
        if self.pinned is not None and cursor is None:
            res.items.insert(0, _post(self.pinned, ptype="post"))
        return res


def _cp(store):
    return store.load_checkpoint("fake", USER, "replies")


def test_incremental_follows_cursor_until_caught_up(tmp_path):
    store = FileStore(tmp_path)
    hist = list(range(400, 380, -1))  # 20 replies, newest first
    rep = sync_user(FakePaged(hist[10:]), store, USER, ["replies"], max_pages=10)  # older half first
    assert rep["kinds"]["replies"]["stop"] == "end"
    prov = FakePaged(hist)
    rep = sync_user(prov, store, USER, ["replies"], max_pages=10)
    k = rep["kinds"]["replies"]
    assert k["stop"] == "caught_up" and k["status"] == "ok"
    assert len(prov.calls) == 4  # pages 0,3,6,9 -> page at 9 reaches already-known item 390
    assert len(store.load_reply_contexts()) == 20


def test_page_budget_does_not_advance_checkpoint_date(tmp_path):
    store = FileStore(tmp_path)
    old = list(range(300, 290, -1))
    sync_user(FakePaged(old), store, USER, ["replies"], max_pages=10)
    newest_before = _cp(store)["newest_created_at"]
    rep = sync_user(FakePaged(list(range(380, 300, -1)) + old), store, USER, ["replies"], max_pages=2)
    k = rep["kinds"]["replies"]
    assert k["stop"] == "page_budget" and k["status"] == "ok_incomplete"
    assert _cp(store)["newest_created_at"] == newest_before  # gap left -> next run re-reads from the top


def test_backfill_resumes_from_saved_cursor_and_finishes(tmp_path):
    store = FileStore(tmp_path)
    hist = list(range(500, 490, -1))  # 10 -> pages of 3: 4 pages
    p1 = FakePaged(hist)
    r1 = sync_user(p1, store, USER, ["replies"], mode="backfill", max_pages=2)
    assert r1["kinds"]["replies"]["stop"] == "page_budget"
    assert _cp(store)["backfill"]["cursor"] == "6" and not _cp(store)["backfill"]["done"]
    p2 = FakePaged(hist)
    r2 = sync_user(p2, store, USER, ["replies"], mode="backfill", max_pages=10)
    assert p2.calls == ["6", "9"] and r2["kinds"]["replies"]["stop"] == "end"
    bf = _cp(store)["backfill"]
    assert bf["done"] and bf["cursor"] is None and bf["pages"] == 4
    assert len(store.load_reply_contexts()) == 10
    assert _cp(store)["newest_created_at"] is not None
    p3 = FakePaged(hist)
    r3 = sync_user(p3, store, USER, ["replies"], mode="backfill", max_pages=10)
    assert p3.calls == [] and r3["kinds"]["replies"]["note"] == "backfill already complete"


def test_backfill_cursor_survives_incremental_runs(tmp_path):
    store = FileStore(tmp_path)
    hist = list(range(600, 590, -1))
    sync_user(FakePaged(hist), store, USER, ["replies"], mode="backfill", max_pages=1)
    sync_user(FakePaged(hist), store, USER, ["replies"], mode="incremental", max_pages=1)
    assert _cp(store)["backfill"]["cursor"] == "3"


def test_pinned_old_post_on_top_does_not_stop_incremental(tmp_path):
    store = FileStore(tmp_path)
    sync_user(FakePaged(list(range(210, 200, -1))), store, USER, ["posts"], max_pages=10)
    prov = FakePaged(list(range(290, 280, -1)) + list(range(210, 200, -1)), pinned=5)
    rep = sync_user(prov, store, USER, ["posts"], max_pages=10)
    assert len(prov.calls) >= 4 and rep["kinds"]["posts"]["stop"] == "caught_up"


def test_suspicious_zero_on_first_page(tmp_path):
    store = FileStore(tmp_path)
    sync_user(FakePaged(list(range(100, 95, -1))), store, USER, ["replies"], max_pages=5)
    rep = sync_user(FakePaged([]), store, USER, ["replies"], max_pages=5)
    assert rep["suspicious"] and rep["kinds"]["replies"]["status"] == "suspicious_zero"


# ---- regressions from review (2026-11-26) -------------------------------------------------
import pytest

from threadsnap.core.provider import BudgetExhausted, SchemaDriftError


class Budgeted(FakePaged):
    def __init__(self, history, budget, **kw):
        super().__init__(history, **kw)
        self.budget = budget

    def get_user_authored_replies(self, username, cursor=None):
        if len(self.calls) >= self.budget:
            raise BudgetExhausted("spent")
        return super().get_user_authored_replies(username, cursor)


def test_request_budget_stops_cleanly_and_keeps_backfill_cursor(tmp_path):
    store = FileStore(tmp_path)
    rep = sync_user(Budgeted(list(range(700, 680, -1)), budget=2), store, USER, ["replies"], mode="backfill", max_pages=50)
    k = rep["kinds"]["replies"]
    assert k["stop"] == "request_budget" and k["pages"] == 2 and k["status"] == "ok_incomplete"
    assert _cp(store)["backfill"]["cursor"] == "6"
    with pytest.raises(BudgetExhausted):  # nothing fetched at all: that is an error, not a clean stop
        sync_user(Budgeted([1, 2], budget=0), FileStore(tmp_path / "b"), USER, ["replies"])


def test_rejected_resume_cursor_is_cleared(tmp_path):
    store = FileStore(tmp_path)
    hist = list(range(800, 790, -1))
    sync_user(FakePaged(hist), store, USER, ["replies"], mode="backfill", max_pages=1)
    assert _cp(store)["backfill"]["cursor"] == "3"

    class Expired(FakePaged):
        def get_user_authored_replies(self, username, cursor=None):
            if cursor:
                raise SchemaDriftError("execution error")
            return super().get_user_authored_replies(username, cursor)

    with pytest.raises(SchemaDriftError):
        sync_user(Expired(hist), store, USER, ["replies"], mode="backfill", max_pages=5)
    bf = _cp(store)["backfill"]
    assert bf["cursor"] is None and bf["restarts"] == 1 and not bf["done"]
    rep = sync_user(FakePaged(hist), store, USER, ["replies"], mode="backfill", max_pages=10)
    assert rep["kinds"]["replies"]["stop"] == "end" and _cp(store)["backfill"]["done"]


def test_first_incremental_over_budget_hands_rest_to_backfill(tmp_path):
    store = FileStore(tmp_path)
    hist = list(range(900, 880, -1))  # 20 items, 7 pages
    rep = sync_user(FakePaged(hist), store, USER, ["replies"], max_pages=2)
    assert rep["kinds"]["replies"]["stop"] == "page_budget"
    cp = _cp(store)
    assert cp["newest_created_at"] is not None  # top date recorded, next incremental can catch up
    assert cp["backfill"]["cursor"] == "6" and cp["backfill"]["seeded_by"] == "incremental"
    sync_user(FakePaged(hist), store, USER, ["replies"], mode="backfill", max_pages=50)
    assert len(store.load_reply_contexts()) == 20 and _cp(store)["backfill"]["done"]
    rep = sync_user(FakePaged([901] + hist), store, USER, ["replies"], max_pages=2)
    assert rep["kinds"]["replies"]["stop"] == "caught_up"


def test_resumed_backfill_does_not_move_newest_date(tmp_path):
    store = FileStore(tmp_path)
    hist = list(range(1000, 990, -1))
    sync_user(FakePaged(hist), store, USER, ["replies"], mode="backfill", max_pages=1)
    top = _cp(store)["newest_created_at"]
    sync_user(FakePaged(hist), store, USER, ["replies"], mode="backfill", max_pages=50)
    assert _cp(store)["newest_created_at"] == top


def test_has_more_without_cursor_is_a_provider_limit_not_a_loop(tmp_path):
    class Wall(FakePaged):
        def get_user_authored_replies(self, username, cursor=None):
            res = super().get_user_authored_replies(username, cursor)
            res.has_more, res.next_cursor = True, None
            res.completeness = Completeness(complete=False, reason="login wall")
            return res

    prov = Wall(list(range(50, 40, -1)))
    rep = sync_user(prov, FileStore(tmp_path), USER, ["replies"], max_pages=20)
    assert prov.calls == [None] and rep["kinds"]["replies"]["stop"] == "provider_limit"
    assert rep["kinds"]["replies"]["status"] == "ok_incomplete"
