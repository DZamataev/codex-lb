import pytest

from app.modules.accounts.codex_lb_member import key_limit_deadline

pytestmark = pytest.mark.unit


def test_key_limit_bounds_and_precedence():
    now = 1000
    boundary = now + 35 * 86400
    assert key_limit_deadline(boundary, now=now, retry_after_at=1100) == boundary
    assert key_limit_deadline(boundary + 1, now, None, now=now, retry_after_at=1100) == 1100
    assert key_limit_deadline(now, now=now, retry_after_at=boundary + 1) == now + 60
