import pytest

from threadsnap.cli import main
from threadsnap.providers.public_web.browser import (
    PublicWebBrowserProvider, normalize_post_ref, validate_username)

BAD_REFS = [
    "https://evil.com/threads.com/post/x",
    "https://threads.com.evil.com/@u/post/abc",
    "https://evil.com/@u/post/abc",
    "http://www.threads.com/@u/post/abc",
    "javascript:alert(1)",
    "file:///etc/passwd",
    "//www.threads.com/@u/post/abc",
    "https://user:pw@www.threads.com/@u/post/abc",
    "https://www.threads.com:8443/@u/post/abc",
    "https://www.threads.com/@u/post/abc/extra",
    "https://www.threads.com/@u/replies",
    "https://www.threads.com/api/graphql",
    "https://www.threads.com/@u/post/abc%2F..",
    "abc/../x", "a b", "", "x" * 65,
    "https://www.threads.com/@u/post/abc\\n.evil",
]


@pytest.mark.parametrize("ref", BAD_REFS)
def test_bad_refs_rejected(ref):
    with pytest.raises(ValueError):
        normalize_post_ref(ref)


def test_good_refs_rebuilt_from_base():
    assert normalize_post_ref("DgM7rqDIDW8") == ("https://www.threads.com/post/DgM7rqDIDW8", "DgM7rqDIDW8")
    assert normalize_post_ref("https://threads.net/@a.b_c/post/XyZ-_1/?utm=1#frag") == (
        "https://www.threads.com/@a.b_c/post/XyZ-_1", "XyZ-_1")
    assert normalize_post_ref("https://www.threads.com/post/abc/")[0] == "https://www.threads.com/post/abc"


@pytest.mark.parametrize("u", ["", "a b", "a/b", "x" * 31, "../x", "evil.com/x", "a;b", "user\\n"])
def test_bad_usernames(u):
    with pytest.raises(ValueError):
        validate_username(u)


def test_good_usernames():
    assert validate_username("zeke_6973") == "zeke_6973" and validate_username("@a.b") == "a.b"


def test_provider_validates_before_any_browser(monkeypatch):
    p = PublicWebBrowserProvider()
    monkeypatch.setattr(p, "_ensure", lambda: (_ for _ in ()).throw(AssertionError("browser started")))
    for call in (p.get_profile, p.get_user_posts, p.get_user_authored_replies):
        with pytest.raises(ValueError):
            call("bad/name")
    with pytest.raises(ValueError):
        p.get_post("https://threads.com.evil.com/post/x")


def test_cli_rejects_bad_input(capsys):
    with pytest.raises(SystemExit) as e:
        main(["posts", "bad/name"])
    assert e.value.code == 2
    assert main(["post", "https://evil.com/threads.com/post/x"]) == 2
