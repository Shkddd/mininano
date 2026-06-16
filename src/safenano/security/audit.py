"""审计日志 — 结构化记录所有安全事件"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from sqlalchemy.ext.asyncio import AsyncSession

from safenano.config import get_config
from safenano.db.models import AuditLog

_logger = logging.getLogger("safenano.audit")


async def log_action(
    session: AsyncSession | None,
    action: str,
    user_id: str | None = None,
    username: str | None = None,
    resource_type: str = "",
    resource_id: str | None = None,
    details: Dict[str, Any] | None = None,
    ip_address: str | None = None,
    result: str = "success",
    sandbox_id: str | None = None,
) -> None:
    """
    记录审计事件

    参数:
        session: 数据库 session（None 则只写文件）
        action: 操作名称 (如 session.create, tool.execute_code)
        user_id: 操作用户 ID
        username: 操作用户名
        resource_type: 资源类型 (session, tool, sandbox, user, config)
        resource_id: 资源标识
        details: 事件详情（自动脱敏）
        ip_address: 来源 IP
        result: 结果 (success, denied, error)
        sandbox_id: 关联沙箱 ID
    """
    cfg = get_config().security.audit
    if not cfg.enabled:
        return

    # 脱敏处理
    if details:
        details = _sanitize_details(details)

    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "user_id": user_id,
        "username": username,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "details": details,
        "ip_address": ip_address,
        "result": result,
        "sandbox_id": sandbox_id,
    }

    # 写入文件日志
    if cfg.log_to_file:
        _logger.info(json.dumps(entry, ensure_ascii=False))

    # 写入数据库
    if cfg.log_to_db and session:
        record = AuditLog(**entry)
        session.add(record)
        try:
            await session.commit()
        except Exception:
            await session.rollback()


def _sanitize_details(details: Dict[str, Any]) -> Dict[str, Any]:
    """对敏感字段进行脱敏"""
    cfg = get_config().security.pii
    if not cfg.enabled:
        return details

    redact = cfg.redaction_string
    sensitive_keys = {"api_key", "password", "secret", "token", "key", "authorization",
                      "credit_card", "ssn", "id_card"}

    result = {}
    for k, v in details.items():
        if any(s in k.lower() for s in sensitive_keys):
            result[k] = redact
        elif isinstance(v, dict):
            result[k] = _sanitize_details(v)
        elif isinstance(v, str) and _is_sensitive_string(v, cfg.patterns):
            result[k] = redact
        else:
            result[k] = v
    return result


def _is_sensitive_string(value: str, patterns: list[str]) -> bool:
    """检查字符串是否包含敏感信息"""
    import re

    # 邮箱
    if "email" in patterns and re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", value):
        return True
    # 手机号（中国 + 国际通用）
    if "phone" in patterns and re.search(r"1[3-9]\d{9}", value):
        return True
    # 身份证
    if "id_card" in patterns and re.search(r"\d{17}[\dXx]", value):
        return True
    # API Key 格式
    if "api_key" in patterns and re.search(r"(sk-|api[-_]?key|token)[:=]\s*\w{16,}", value, re.I):
        return True
    return False
