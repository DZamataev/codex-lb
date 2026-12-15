"""Ingress mark that keeps codex-lb upstream members off one request.

Images and Chat Completions run through the shared Responses service, whose
selection sites opt members in for native Responses traffic. The route wraps
its stream in ``codex_lb_members_ineligible_stream``; while that stream runs,
``ProxyService._select_account_with_budget`` treats members as ineligible
whatever its caller passed.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypeVar

from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest, extract_input_file_ids

_ItemT = TypeVar("_ItemT")

_members_ineligible: ContextVar[bool] = ContextVar("codex_lb_members_ineligible", default=False)


def request_allows_codex_lb_members(payload: ResponsesRequest | ResponsesCompactRequest) -> bool:
    """Whether a codex-lb upstream member may serve ``payload``: never when it references a ``file_id``.

    Members take no uploads, so a request whose pin lookup misses must not
    fall through to a member either.
    """
    return not extract_input_file_ids(payload.input)


def codex_lb_members_ineligible() -> bool:
    return _members_ineligible.get()


@contextmanager
def codex_lb_members_ineligible_scope(active: bool = True) -> Generator[None]:
    """Mark members ineligible for the selections and admission checks run inside the block."""
    token = _members_ineligible.set(True) if active else None
    try:
        yield
    finally:
        if token is not None:
            _members_ineligible.reset(token)


async def codex_lb_members_ineligible_stream(stream: AsyncIterator[_ItemT]) -> AsyncGenerator[_ItemT]:
    """Iterate ``stream`` with members ineligible for every selection it makes.

    The mark is set only around each step, so it never leaks into the
    consumer's context (a shared task or a later request).
    """
    iterator = aiter(stream)
    try:
        while True:
            token = _members_ineligible.set(True)
            try:
                item = await anext(iterator)
            except StopAsyncIteration:
                return
            finally:
                _members_ineligible.reset(token)
            yield item
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            token = _members_ineligible.set(True)
            try:
                await aclose()
            finally:
                _members_ineligible.reset(token)
