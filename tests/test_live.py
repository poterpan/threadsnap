import os

import pytest

pytestmark = [pytest.mark.live, pytest.mark.skipif(not os.environ.get("THREADSNAP_LIVE_USER"),
                                                reason="set THREADSNAP_LIVE_USER to a public account with posts and replies")]
USER = os.environ.get("THREADSNAP_LIVE_USER", "")


def test_live_public_web():
    from threadsnap.providers.public_web.browser import PublicWebBrowserProvider

    with PublicWebBrowserProvider() as prov:
        posts = prov.get_user_posts(USER)
        assert posts.http_status == 200 and len(posts.items) >= 1
        assert posts.completeness.visible_limit_hit  # anonymous view is always limited
        assert not posts.completeness.complete
        replies = prov.get_user_authored_replies(USER)
        assert len(replies.items) >= 1
        assert all(c.reply.author.username == USER for c in replies.items)
