"""数据库 session 管理（独立模块避免循环导入）"""

from __future__ import annotations

from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession


# 全局 DB session 工厂（由 server.py 的 lifespan 初始化）
_db_session_factory = None


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入：数据库 session"""
    global _db_session_factory
    async with _db_session_factory() as session:
        yield session


def get_session_factory():
    global _db_session_factory
    return _db_session_factory


def set_session_factory(factory):
    """由 server.py 的 lifespan 调用，初始化 session 工厂"""
    global _db_session_factory
    _db_session_factory = factory
