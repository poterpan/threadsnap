import pytest

pytestmark = pytest.mark.live


def test_live_public_web_zeke():
    from threadsnap.providers.public_web.browser import PublicWebBrowserProvider

    with PublicWebBrowserProvider() as prov:
        posts = prov.get_user_posts("zeke_6973")
        assert posts.http_status == 200 and len(posts.items) >= 1
        assert posts.completeness.visible_limit_hit  # anonymous view is always limited
        assert not posts.completeness.complete
        replies = prov.get_user_authored_replies("zeke_6973")
        assert len(replies.items) >= 1
        assert all(c.reply.author.username == "zeke_6973" for c in replies.items)
