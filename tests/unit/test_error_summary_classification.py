from __future__ import annotations

import pytest

from app.modules.request_logs.error_summary import (
    classify_error_class,
    effective_error_code,
    is_cancelled_row,
    is_owner_unavailable_message,
)

OWNER_MESSAGE = "Previous response owner account is unavailable; retry later."


@pytest.mark.parametrize(
    ("error_code", "upstream_error_code", "status_code", "message", "expected"),
    [
        ("invalid_api_key", None, None, None, "auth"),
        ("member_auth_rejected", "invalid_api_key", None, None, "auth"),
        ("member_forbidden", None, None, None, "auth"),
        ("token_expired", None, None, None, "auth"),
        ("refresh_token_reused", None, None, None, "auth"),
        ("account_auth_invalidated", None, None, None, "auth"),
        ("account_deactivated", None, None, None, "auth"),
        ("deactivated_workspace", None, None, None, "auth"),
        (None, None, 401, None, "auth"),
        (None, None, 403, None, "auth"),
        ("usage_limit_reached", None, None, None, "rate_limit"),
        ("rate_limit_exceeded", None, None, None, "rate_limit"),
        (None, None, 429, None, "rate_limit"),
        ("insufficient_quota", None, None, None, "quota"),
        ("quota_exceeded", None, None, None, "quota"),
        ("usage_not_included", None, None, None, "quota"),
        ("server_is_overloaded", None, None, None, "overloaded"),
        ("overloaded_error", None, None, None, "overloaded"),
        ("upstream_error", "server_is_overloaded", None, None, "overloaded"),
        ("server_error", None, None, None, "server_error"),
        ("upstream_error", None, None, None, "server_error"),
        ("upstream_request_timeout", None, None, None, "server_error"),
        ("member_redirect_refused", None, None, None, "server_error"),
        (None, None, 503, None, "server_error"),
        ("stream_incomplete", None, None, None, "stream_broken"),
        ("upstream_unavailable", None, None, "HTTP bridge is closed", "stream_broken"),
        ("previous_response_owner_unavailable", None, None, None, "continuity"),
        ("previous_response_not_found", None, None, None, "continuity"),
        ("continuity_owner_unavailable", None, None, None, "continuity"),
        ("upstream_unavailable", None, None, OWNER_MESSAGE, "continuity"),
        ("member_no_accounts", None, None, None, "member_capacity"),
        ("member_model_unavailable", None, None, None, "member_capacity"),
        ("cyber_policy", None, None, None, "policy"),
        ("misalignment_policy_violation", None, None, None, "policy"),
        ("content_policy_violation", None, None, None, "policy"),
        ("mystery_error", None, None, None, "other"),
        (None, None, None, None, "other"),
    ],
)
def test_classify_error_class_table(
    error_code: str | None,
    upstream_error_code: str | None,
    status_code: int | None,
    message: str | None,
    expected: str,
) -> None:
    assert classify_error_class(error_code, upstream_error_code, status_code, message) == expected


@pytest.mark.parametrize(
    ("status", "error_code", "expected"),
    [
        ("success", None, False),
        ("error", "server_error", False),
        ("error", "interrupted", True),
        ("error", None, False),
        ("cancelled", "client_disconnected", True),
        ("cancelled", "interrupted", True),
        ("cancelled", None, True),
    ],
)
def test_is_cancelled_row_matches_request_logs_rule(status: str, error_code: str | None, expected: bool) -> None:
    assert is_cancelled_row(status, error_code) is expected


def test_effective_error_code_prefers_concrete_code() -> None:
    assert effective_error_code("server_is_overloaded", None, None) == "server_is_overloaded"
    assert effective_error_code("upstream_error", "server_is_overloaded", 503) == "server_is_overloaded"
    assert effective_error_code(None, "rate_limit_exceeded", 429) == "rate_limit_exceeded"
    assert effective_error_code(None, None, 502) == "http_502"
    assert effective_error_code(None, None, None) == "unknown"


def test_owner_message_check_requires_owner_and_unavailable() -> None:
    assert is_owner_unavailable_message(OWNER_MESSAGE) is True
    assert is_owner_unavailable_message("Previous response owner differs while streaming") is False
    assert is_owner_unavailable_message(None) is False


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (401, "auth"),
        (403, "auth"),
        (429, "rate_limit"),
        (500, "server_error"),
        (503, "server_error"),
    ],
)
@pytest.mark.parametrize("generic_code", ["upstream_error", "server_error"])
def test_generic_code_uses_recorded_status_before_generic_fallback(
    generic_code: str, status_code: int, expected: str
) -> None:
    assert classify_error_class(generic_code, None, status_code) == expected
    assert classify_error_class(generic_code, generic_code, status_code) == expected


def test_specific_code_still_beats_recorded_status() -> None:
    assert classify_error_class("invalid_api_key", None, 429) == "auth"
    assert classify_error_class("server_is_overloaded", None, 429) == "overloaded"
    assert classify_error_class("upstream_error", "server_is_overloaded", 429) == "overloaded"
