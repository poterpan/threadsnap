from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .models import PaginatedResult, Post, Profile, ReplyContext


@runtime_checkable
class ThreadsProvider(Protocol):
    name: str

    def capabilities(self) -> dict[str, Any]:
        """Per-method support flag and limitation notes."""
        ...

    def get_profile(self, username: str) -> Profile | None: ...

    def get_user_posts(self, username: str, cursor: str | None = None) -> PaginatedResult[Post]:
        """Posts (incl. self-thread continuations) authored by the user."""
        ...

    def get_user_authored_replies(
        self, username: str, cursor: str | None = None
    ) -> PaginatedResult[ReplyContext]:
        """Replies the user AUTHORED, each with its parent context."""
        ...

    def get_post(self, url_or_code: str) -> Post | None: ...

    def get_post_replies(
        self, url_or_code: str, cursor: str | None = None
    ) -> PaginatedResult[Post]:
        """Other people's replies shown UNDER a post."""
        ...


class ProviderError(RuntimeError):
    """Base for provider failures the sync layer knows how to react to."""


class SchemaDriftError(ProviderError):
    """The source answered, but not in the shape we understand (rotated ids, missing page_info...)."""


class BudgetExhausted(ProviderError):
    """The provider's per-run request budget is spent; stop cleanly, keep what was collected."""
