from __future__ import annotations

from collections.abc import AsyncIterator

from app.core.openai.requests import ResponsesRequest
from app.modules.proxy.member_ingress import (
    codex_lb_members_ineligible,
    codex_lb_members_ineligible_stream,
    request_allows_codex_lb_members,
)


async def test_ingress_mark_holds_inside_the_stream_and_never_leaks_out() -> None:
    seen: list[bool] = []
    closed: list[bool] = []

    async def upstream() -> AsyncIterator[str]:
        try:
            seen.append(codex_lb_members_ineligible())
            yield "a"
            seen.append(codex_lb_members_ineligible())
            yield "b"
        finally:
            closed.append(codex_lb_members_ineligible())

    stream = codex_lb_members_ineligible_stream(upstream())
    assert await anext(stream) == "a"
    assert codex_lb_members_ineligible() is False
    assert await anext(stream) == "b"
    await stream.aclose()

    assert seen == [True, True]
    assert closed == [True]
    assert codex_lb_members_ineligible() is False


def test_file_bearing_requests_never_allow_members() -> None:
    plain = ResponsesRequest(model="gpt-5.2", instructions="", input="hi")
    with_file = ResponsesRequest(
        model="gpt-5.2",
        instructions="",
        input=[{"role": "user", "content": [{"type": "input_file", "file_id": "file_unpinned"}]}],
    )

    assert request_allows_codex_lb_members(plain) is True
    assert request_allows_codex_lb_members(with_file) is False
