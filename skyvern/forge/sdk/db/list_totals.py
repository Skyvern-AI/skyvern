from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, func, select

from skyvern.forge.sdk.db.statement_timeout import reapply_statement_budget, start_statement_budget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

LIST_TOTAL_CAP = 10_000
LIST_TOTAL_STATEMENT_TIMEOUT_SECONDS = 5
# End to end, pool checkout included, so a ready page never waits on a starved pool; just above the statement budget.
LIST_TOTAL_DEADLINE_SECONDS = 6


@dataclass(frozen=True)
class ListTotal:
    count: int
    capped: bool

    @classmethod
    def from_counted(cls, counted: int, cap: int) -> ListTotal:
        return cls(count=min(counted, cap), capped=counted > cap)


async def start_list_total_budget(session: AsyncSession) -> float | None:
    """Apply the count's statement timeout and return when its budget runs out; None off PostgreSQL."""
    if session.bind.dialect.name != "postgresql":
        return None
    return await start_statement_budget(session, LIST_TOTAL_STATEMENT_TIMEOUT_SECONDS)


async def reapply_list_total_budget(session: AsyncSession, budget_expires_at: float | None) -> None:
    if budget_expires_at is not None:
        await reapply_statement_budget(session, budget_expires_at)


async def count_up_to(session: AsyncSession, query: Select[Any], cap: int) -> int:
    """Count the rows of ``query`` but stop at ``cap + 1``: a result above ``cap`` means the count was cut off."""
    limited = query.limit(cap + 1).subquery()
    return (await session.execute(select(func.count()).select_from(limited))).scalar_one()
