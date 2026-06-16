"""审批流 — 敏感操作需人工审核"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from dataclasses import dataclass, field

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from safenano.config import get_config
from safenano.db.models import Approval


@dataclass
class ApprovalRequest:
    action: str
    resource: str
    reason: str = ""
    user_id: str = ""
    session_id: str = ""
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ApprovalResult:
    approved: bool
    approval_id: Optional[str] = None
    message: str = ""


# ---------------------------------------------------------------------------
# 审批检查
# ---------------------------------------------------------------------------

async def requires_approval(action: str) -> bool:
    """检查某个操作是否需要审批"""
    cfg = get_config().security.approval
    if not cfg.enabled:
        return False

    for rule in cfg.require_for:
        if action.startswith(rule):
            return True
    return False


def is_auto_approved(resource: str) -> bool:
    """检查资源是否自动放行"""
    import fnmatch
    cfg = get_config().security.approval
    for domain in cfg.auto_approve_domains:
        if fnmatch.fnmatch(resource, domain):
            return True
    return False


# ---------------------------------------------------------------------------
# 创建审批
# ---------------------------------------------------------------------------

async def create_approval(
    session: AsyncSession,
    req: ApprovalRequest,
) -> ApprovalResult:
    """创建审批请求"""
    if is_auto_approved(req.resource):
        return ApprovalResult(approved=True, message="资源在自动放行列表中")

    cfg = get_config().security.approval
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=cfg.approval_timeout)

    record = Approval(
        id=str(uuid.uuid4()),
        session_id=req.session_id,
        user_id=req.user_id,
        action=req.action,
        resource=req.resource,
        reason=req.reason,
        status="pending",
        expires_at=expires_at,
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)

    return ApprovalResult(
        approved=False,
        approval_id=record.id,
        message=f"操作需审批: {req.action} {req.resource}，审批 ID: {record.id[:8]}...",
    )


# ---------------------------------------------------------------------------
# 审批操作
# ---------------------------------------------------------------------------

async def approve_request(session: AsyncSession, approval_id: str, approver_id: str) -> bool:
    """批准请求"""
    result = await session.execute(
        update(Approval)
        .where(Approval.id == approval_id, Approval.status == "pending")
        .values(status="approved", approved_by=approver_id, approved_at=datetime.now(timezone.utc))
    )
    await session.commit()
    return result.rowcount > 0


async def deny_request(session: AsyncSession, approval_id: str, approver_id: str) -> bool:
    """拒绝请求"""
    result = await session.execute(
        update(Approval)
        .where(Approval.id == approval_id, Approval.status == "pending")
        .values(status="denied", approved_by=approver_id, approved_at=datetime.now(timezone.utc))
    )
    await session.commit()
    return result.rowcount > 0


async def check_approval_status(session: AsyncSession, approval_id: str) -> Optional[str]:
    """检查审批状态"""
    result = await session.execute(
        select(Approval).where(Approval.id == approval_id)
    )
    record = result.scalar_one_or_none()
    if not record:
        return None
    # 检查过期
    if record.status == "pending" and record.expires_at < datetime.now(timezone.utc):
        record.status = "expired"
        await session.commit()
        return "expired"
    return record.status
