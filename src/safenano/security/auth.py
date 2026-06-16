"""认证 & 授权 — JWT + BCrypt + RBAC"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from safenano.config import get_config

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


# ---------------------------------------------------------------------------
# Password Hashing
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    return _pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return _pwd_context.verify(plain, hashed)


# ---------------------------------------------------------------------------
# JWT
# ---------------------------------------------------------------------------

def create_access_token(user_id: str, username: str, role: str) -> str:
    cfg = get_config().security.auth
    expire = datetime.now(timezone.utc) + timedelta(minutes=cfg.access_token_expire_minutes)
    payload = {
        "sub": user_id,
        "username": username,
        "role": role,
        "type": "access",
        "iat": datetime.now(timezone.utc),
        "exp": expire,
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, get_config().server.secret_key, algorithm=cfg.jwt_algorithm)


def create_refresh_token(user_id: str) -> str:
    cfg = get_config().security.auth
    expire = datetime.now(timezone.utc) + timedelta(days=cfg.refresh_token_expire_days)
    payload = {
        "sub": user_id,
        "type": "refresh",
        "exp": expire,
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, get_config().server.secret_key, algorithm=cfg.jwt_algorithm)


def decode_token(token: str) -> Optional[Dict[str, Any]]:
    """验证 JWT 返回 payload，失败返回 None"""
    try:
        cfg = get_config()
        payload = jwt.decode(token, cfg.server.secret_key, algorithms=[cfg.security.auth.jwt_algorithm])
        return payload
    except JWTError:
        return None


# ---------------------------------------------------------------------------
# RBAC
# ---------------------------------------------------------------------------

def check_permission(role: str, required_permission: str) -> bool:
    """检查角色是否有权限（支持通配符 *）"""
    cfg = get_config()
    role_cfg = cfg.users.roles.get(role)
    if not role_cfg:
        return False

    perms = role_cfg.permissions
    # admin 通配
    if "*" in perms:
        return True

    for p in perms:
        if p.endswith(":*"):
            # session:* 匹配 session:own, session:read 等
            prefix = p[:-2]
            if required_permission.startswith(prefix):
                return True
        if p == required_permission:
            return True
    return False


# ---------------------------------------------------------------------------
# FastAPI 依赖注入辅助
# ---------------------------------------------------------------------------

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

_security = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_security),
) -> Dict[str, Any]:
    """FastAPI 依赖：从 Bearer token 解析当前用户"""
    if not credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未提供认证信息")

    cfg = get_config()
    if not cfg.security.auth.enabled:
        return {"sub": "anonymous", "username": "anonymous", "role": "admin"}

    payload = decode_token(credentials.credentials)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token 无效或已过期")
    return payload


def require_permission(permission: str):
    """FastAPI 依赖工厂：检查用户是否有指定权限"""
    async def _checker(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        if not check_permission(user.get("role", "member"), permission):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"权限不足: 需要 {permission}")
        return user
    return _checker
