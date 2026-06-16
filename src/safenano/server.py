"""FastAPI 应用入口"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy import select

from safenano.config import get_config, load_config
from safenano.db.models import Base, User
from safenano.db.session import set_session_factory, get_db as _get_db, get_session_factory
from safenano.llm.provider import init_providers
from safenano.sandbox.docker_sandbox import init_sandbox
from safenano.security.auth import hash_password


# 给 web.py 用的 get_db
get_db = _get_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期"""
    global _db_session_factory

    # 启动
    load_config()
    init_providers()
    init_sandbox()

    cfg = get_config()
    engine = create_async_engine(cfg.database.url, echo=False)
    set_session_factory(async_sessionmaker(engine, expire_on_commit=False))
    _db_session_factory = get_session_factory()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # 创建默认 demo 用户
    async with _db_session_factory() as session:
        result = await session.execute(select(User).where(User.username == "demo"))
        if not result.scalar_one_or_none():
            demo = User(
                username="demo",
                display_name="Demo User",
                hashed_password=hash_password("demo123"),
                role="admin",
            )
            session.add(demo)
            await session.commit()

    app.state.engine = engine

    yield

    # 关闭
    await engine.dispose()


def create_app() -> FastAPI:
    """创建 FastAPI 应用实例"""
    cfg = get_config()

    app = FastAPI(
        title="SafeNano API",
        description="企业级安全 Agent 平台",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.server.allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 注册路由
    from safenano.gateway.web import router as web_router
    app.include_router(web_router, prefix="/api")

    @app.get("/health")
    async def health():
        return {"status": "ok", "version": "0.1.0", "providers": list(get_config().llm.providers.keys())}

    return app


app = create_app()
