from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth.dashboard_access import Permission
from app.core.auth.dependencies import (
    require_dashboard_permission,
    set_dashboard_error_format,
    validate_dashboard_session,
)
from app.db.session import get_session
from app.modules.request_logs.error_summary import load_error_summary
from app.modules.shared.schemas import DashboardModel

router = APIRouter(
    prefix="/api/accounts",
    tags=["dashboard"],
    dependencies=[
        Depends(validate_dashboard_session),
        Depends(require_dashboard_permission(Permission.ACCOUNTS_READ)),
        Depends(set_dashboard_error_format),
    ],
)


class AccountErrorClassSummary(DashboardModel):
    error_class: str = Field(alias="class")
    count: int
    top_codes: list[str] = Field(default_factory=list)


class AccountErrorSummary(DashboardModel):
    account_id: str
    kind: str
    request_count: int
    error_count: int
    cancelled_count: int
    error_rate: float
    last_error_at: datetime | None = None
    last_error_code: str | None = None
    classes: list[AccountErrorClassSummary] = Field(default_factory=list)


class AccountErrorSummaryResponse(DashboardModel):
    accounts: list[AccountErrorSummary] = Field(default_factory=list)
    fleet_error_rate: float
    fleet_error_count: int
    fleet_request_count: int
    generated_at: datetime


@router.get("/error-summary", response_model=AccountErrorSummaryResponse)
async def get_account_error_summary(
    session: AsyncSession = Depends(get_session),
) -> AccountErrorSummaryResponse:
    summary = await load_error_summary(session)
    return AccountErrorSummaryResponse(
        accounts=[
            AccountErrorSummary(
                account_id=account.account_id,
                kind=account.kind,
                request_count=account.request_count,
                error_count=account.error_count,
                cancelled_count=account.cancelled_count,
                error_rate=account.error_rate,
                last_error_at=account.last_error_at,
                last_error_code=account.last_error_code,
                classes=[
                    AccountErrorClassSummary(
                        error_class=item.error_class,
                        count=item.count,
                        top_codes=list(item.top_codes),
                    )
                    for item in account.classes
                ],
            )
            for account in summary.accounts
        ],
        fleet_error_rate=summary.fleet_error_rate,
        fleet_error_count=summary.fleet_error_count,
        fleet_request_count=summary.fleet_request_count,
        generated_at=summary.generated_at,
    )
