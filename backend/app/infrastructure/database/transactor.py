"""Infrastructure adapter for the application ``Transactor`` port."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.application.common.ports import Transactor


class SqlSessionTransactor(Transactor):
    """Transactor bound to a request-scoped SQLAlchemy async session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def commit(self) -> None:
        await self._session.commit()

    async def rollback(self) -> None:
        await self._session.rollback()
