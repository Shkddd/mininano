"""Web 网关 — FastAPI REST API + SSE + WebSocket + 全功能 Chat UI"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from safenano.agent.orchestrator import AgentContext, AgentOrchestrator
from safenano.config import get_config
from safenano.db.models import Message as MessageModel, Session as SessionModel, User
from safenano.security.auth import (
    create_access_token, create_refresh_token, decode_token,
    get_current_user, hash_password, require_permission, verify_password,
)
from safenano.security.audit import log_action
from safenano.security.approval import create_approval, ApprovalRequest

from safenano.db.session import get_db

# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter()

# 活跃的 agent 上下文（生产环境需用 Redis）
_active_sessions: Dict[str, AgentContext] = {}
# 当前 SSE 客户端连接（用于检测新的 SSE 连接时刷新页面）
_sse_clients: Dict[str, List[Any]] = {}


# ==================== Pydantic 模型 ====================

class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    username: str
    password: str


class ChatRequest(BaseModel):
    message: str


class RefreshRequest(BaseModel):
    refresh_token: str


class SkillRunRequest(BaseModel):
    name: str
    args: Dict[str, Any] = {}


# ==================== 认证 ====================

@router.post("/auth/register")
async def register(req: RegisterRequest, db: AsyncSession = Depends(get_db)):
    """注册用户"""
    result = await db.execute(select(User).where(User.username == req.username))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="用户名已存在")

    user = User(
        id=str(uuid.uuid4()),
        username=req.username,
        display_name=req.username,
        hashed_password=hash_password(req.password),
    )
    db.add(user)
    await db.commit()
    return {"message": "注册成功", "user_id": user.id}


@router.post("/auth/login")
async def login(req: LoginRequest, db: AsyncSession = Depends(get_db)):
    """登录获取 JWT"""
    result = await db.execute(select(User).where(User.username == req.username))
    user = result.scalar_one_or_none()
    if not user or not verify_password(req.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    access = create_access_token(user.id, user.username, user.role)
    refresh = create_refresh_token(user.id)
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "bearer",
        "user": {"id": user.id, "username": user.username, "role": user.role},
    }


@router.post("/auth/refresh")
async def refresh(req: RefreshRequest):
    """刷新 access token"""
    payload = decode_token(req.refresh_token)
    if not payload or payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="无效的 refresh token")
    access = create_access_token(payload["sub"], payload.get("username", ""), payload.get("role", "member"))
    return {"access_token": access, "token_type": "bearer"}


# ==================== 会话 ====================

@router.get("/sessions")
async def list_sessions(user: Dict[str, Any] = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    """列出用户会话"""
    result = await db.execute(
        select(SessionModel).where(SessionModel.user_id == user["sub"]).order_by(SessionModel.updated_at.desc())
    )
    sessions = result.scalars().all()
    return [
        {
            "id": s.id,
            "title": s.title,
            "status": s.status,
            "created_at": s.created_at.isoformat(),
            "message_count": len(s.messages) if s.messages else 0,
        }
        for s in sessions
    ]


@router.post("/sessions")
async def create_session(user: Dict[str, Any] = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    """创建新会话"""
    session = SessionModel(
        id=str(uuid.uuid4()),
        user_id=user["sub"],
        title="新对话",
    )
    db.add(session)
    await db.commit()
    return {"session_id": session.id}


# ==================== 聊天（非流式） ====================

@router.post("/chat/{session_id}")
async def chat(session_id: str, message: str,
               user: Dict[str, Any] = Depends(get_current_user),
               db: AsyncSession = Depends(get_db)):
    """发送消息并获取回复（非流式，向后兼容）"""
    ctx = _get_or_create_context(session_id, user)
    orchestrator = AgentOrchestrator(ctx)
    response = await orchestrator.run_sync(message)

    # 保存到数据库
    await _save_messages(db, session_id, message, response)
    await log_action(db, "chat.send", user_id=user["sub"], username=user.get("username"),
                     resource_type="session", resource_id=session_id)

    return {"response": response}


# ==================== 聊天（SSE 流式） ====================

@router.get("/chat/{session_id}/stream")
async def chat_stream(session_id: str, message: str,
                      user: Dict[str, Any] = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    """流式聊天 SSE — 返回结构化事件"""
    ctx = _get_or_create_context(session_id, user)
    orchestrator = AgentOrchestrator(ctx)

    async def event_stream():
        full_response = ""

        async for event in orchestrator.run_events(message):
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            if event["type"] == "text":
                full_response += event["content"]

        # 保存到数据库
        msg = MessageModel(id=str(uuid.uuid4()), session_id=session_id, role="user", content=message)
        msg2 = MessageModel(id=str(uuid.uuid4()), session_id=session_id, role="assistant", content=full_response)
        db.add(msg)
        db.add(msg2)
        await db.commit()

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ==================== WebSocket ====================

@router.websocket("/ws/{session_id}")
async def websocket_chat(websocket: WebSocket, session_id: str):
    """WebSocket 实时对话 — 双向推送结构化事件"""
    await websocket.accept()

    # 简易认证（取 query param token）
    token = websocket.query_params.get("token", "")
    payload = decode_token(token)
    if not payload:
        await websocket.send_json({"type": "error", "content": "未认证"})
        await websocket.close()
        return

    user = {"sub": payload["sub"], "username": payload.get("username", "")}
    ctx = _get_or_create_context(session_id, user)

    try:
        while True:
            data = await websocket.receive_json()
            message = data.get("message", "")
            if not message:
                continue

            orchestrator = AgentOrchestrator(ctx)
            async for event in orchestrator.run_events(message):
                await websocket.send_json(event)

    except WebSocketDisconnect:
        pass


# ==================== 沙箱 API ====================

def _get_sandbox():
    """获取当前沙箱实例"""
    from safenano.sandbox.docker_sandbox import get_sandbox
    return get_sandbox()


@router.get("/sandbox/status")
async def sandbox_status(user: Dict[str, Any] = Depends(get_current_user)):
    """获取沙箱运行状态"""
    sandbox_id = _active_sessions.get(user["sub"], None)
    if not sandbox_id:
        return {"active": False}
    # 查找用户的活跃 session
    for sid, ctx in _active_sessions.items():
        if ctx.user_id == user["sub"] and ctx.sandbox_id:
            sandbox = _get_sandbox()
            status = await sandbox.get_status(ctx.sandbox_id)
            return {
                "active": True,
                "sandbox_id": ctx.sandbox_id,
                "status": status,
            }
    return {"active": False}


@router.get("/sandbox/{session_id}/files")
async def sandbox_list_files(session_id: str,
                              path: str = "",
                              user: Dict[str, Any] = Depends(get_current_user)):
    """列出沙箱中的文件"""
    ctx = _active_sessions.get(session_id)
    if not ctx or not ctx.sandbox_id:
        return {"files": [], "error": "沙箱未启动"}
    sandbox = _get_sandbox()
    files = await sandbox.list_files(ctx.sandbox_id, path)
    return {"files": files}


@router.get("/sandbox/{session_id}/files/{file_path:path}")
async def sandbox_read_file(session_id: str, file_path: str,
                             user: Dict[str, Any] = Depends(get_current_user)):
    """读取沙箱中的文件内容"""
    ctx = _active_sessions.get(session_id)
    if not ctx or not ctx.sandbox_id:
        raise HTTPException(status_code=404, detail="沙箱未启动")
    sandbox = _get_sandbox()
    content = await sandbox.read_file(ctx.sandbox_id, file_path)
    if content is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    return {"content": content}


# ==================== Skill API ====================

_SKILL_DIR = os.path.expanduser("~/.hermes/skills")


def _get_skills_dir():
    """获取技能目录，不存在则创建"""
    os.makedirs(_SKILL_DIR, exist_ok=True)
    return _SKILL_DIR


@router.get("/skills")
async def list_skills(user: Dict[str, Any] = Depends(get_current_user)):
    """列出所有可用技能"""
    skill_dir = _get_skills_dir()
    skills = []
    for name in sorted(os.listdir(skill_dir)):
        skill_path = os.path.join(skill_dir, name)
        if os.path.isdir(skill_path):
            meta_path = os.path.join(skill_path, "SKILL.md")
            if os.path.exists(meta_path):
                try:
                    with open(meta_path) as f:
                        content = f.read()
                except Exception:
                    content = ""
            else:
                content = ""
            skills.append({
                "name": name,
                "path": skill_path,
                "has_meta": bool(content),
                "meta_preview": content[:200] if content else "",
            })
    return {"skills": skills}


@router.get("/skills/{name}")
async def get_skill(name: str, user: Dict[str, Any] = Depends(get_current_user)):
    """获取技能详情"""
    skill_path = os.path.join(_get_skills_dir(), name)
    if not os.path.isdir(skill_path):
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")
    meta_path = os.path.join(skill_path, "SKILL.md")
    meta_content = ""
    if os.path.exists(meta_path):
        with open(meta_path) as f:
            meta_content = f.read()

    # 列出所有文件
    files = []
    for root, dirs, filenames in os.walk(skill_path):
        for fn in filenames:
            rel = os.path.relpath(os.path.join(root, fn), skill_path)
            files.append(rel)

    return {
        "name": name,
        "path": skill_path,
        "meta": meta_content,
        "files": sorted(files),
    }


@router.post("/skills/{name}/run")
async def run_skill(name: str, req: SkillRunRequest,
                    user: Dict[str, Any] = Depends(get_current_user)):
    """运行一个技能（执行 SKILL.md 中定义的动作）"""
    skill_path = os.path.join(_get_skills_dir(), name, "SKILL.md")
    if not os.path.exists(skill_path):
        raise HTTPException(status_code=404, detail=f"技能 '{name}' 不存在")

    with open(skill_path) as f:
        content = f.read()

    # 以当前用户身份启动一个包含技能上下文的对话
    session_id = str(uuid.uuid4())
    ctx = AgentContext(
        session_id=session_id,
        user_id=user["sub"],
        provider=get_config().llm.default_provider,
        model=get_config().llm.providers[get_config().llm.default_provider].model,
        system_prompt=f"你正在使用技能 '{name}'。技能内容:\n\n{content}\n\n请根据技能要求完成任务。",
    )

    prompt = req.args.get("prompt", f"根据技能 '{name}' 执行任务")
    orchestrator = AgentOrchestrator(ctx)

    response = await orchestrator.run_sync(prompt)
    return {"session_id": session_id, "response": response}


# ==================== 内部辅助 ====================

def _get_or_create_context(session_id: str, user: Dict[str, Any]) -> AgentContext:
    """获取或创建 AgentContext"""
    if session_id not in _active_sessions:
        ctx = AgentContext(
            session_id=session_id,
            user_id=user["sub"],
            provider=get_config().llm.default_provider,
            model=get_config().llm.providers[get_config().llm.default_provider].model,
            system_prompt="",
        )
        _active_sessions[session_id] = ctx
    return _active_sessions[session_id]


async def _save_messages(db: AsyncSession, session_id: str, user_msg: str, assistant_msg: str):
    """保存对话到数据库"""
    msg = MessageModel(
        id=str(uuid.uuid4()),
        session_id=session_id,
        role="user",
        content=user_msg,
    )
    db.add(msg)
    msg2 = MessageModel(
        id=str(uuid.uuid4()),
        session_id=session_id,
        role="assistant",
        content=assistant_msg,
    )
    db.add(msg2)
    await db.commit()


# ==================== 管理端点 ====================

@router.get("/admin/audit-logs")
async def get_audit_logs(limit: int = 50,
                         user: Dict[str, Any] = Depends(require_permission("audit:read")),
                         db: AsyncSession = Depends(get_db)):
    """获取审计日志（仅 auditor/admin）"""
    from safenano.db.models import AuditLog
    from sqlalchemy import desc

    result = await db.execute(
        select(AuditLog).order_by(desc(AuditLog.timestamp)).limit(limit)
    )
    logs = result.scalars().all()
    return [
        {
            "id": log.id,
            "timestamp": log.timestamp.isoformat(),
            "action": log.action,
            "username": log.username,
            "resource_type": log.resource_type,
            "result": log.result,
            "details": log.details,
        }
        for log in logs
    ]


@router.get("/admin/sessions")
async def admin_list_sessions(limit: int = 20,
                              user: Dict[str, Any] = Depends(require_permission("session:*"))):
    """管理端查看所有活跃会话"""
    active = [
        {
            "session_id": sid,
            "user_id": ctx.user_id,
            "message_count": len(ctx.messages),
            "sandbox_id": ctx.sandbox_id,
        }
        for sid, ctx in _active_sessions.items()
    ]
    return active[-limit:]


@router.post("/admin/sandbox/{sandbox_id}/stop")
async def stop_sandbox(sandbox_id: str,
                       user: Dict[str, Any] = Depends(require_permission("sandbox:read"))):
    """强制停止沙箱"""
    from safenano.sandbox.docker_sandbox import get_sandbox
    sandbox = get_sandbox()
    result = await sandbox.stop(sandbox_id)
    return {"stopped": result}


# ==================== 前端 SPA ====================

_UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SafeNano — 安全 AI 助手</title>
<style>
/* ===== Reset & Base ===== */
*{margin:0;padding:0;box-sizing:border-box}
:root{--bg:#0f172a;--bg2:#1e293b;--bg3:#334155;--fg:#e2e8f0;--fg2:#94a3b8;--accent:#3b82f6;--accent2:#8b5cf6;--green:#22c55e;--red:#ef4444;--orange:#f59e0b;--border:#334155;--radius:8px;--font: -apple-system, system-ui, 'SF Mono', monospace}
html,body{height:100%;background:var(--bg);color:var(--fg);font-family:var(--font);font-size:14px;overflow:hidden}

/* ===== Layout ===== */
.app{display:flex;height:100vh;overflow:hidden}
.sidebar{width:280px;min-width:280px;background:var(--bg2);border-right:1px solid var(--border);display:flex;flex-direction:column;overflow:hidden}
.main{flex:1;display:flex;flex-direction:column;overflow:hidden}
.panel-right{width:380px;min-width:380px;background:var(--bg2);border-left:1px solid var(--border);display:flex;flex-direction:column;overflow:hidden}

/* ===== Sidebar ===== */
.sidebar-header{padding:16px;border-bottom:1px solid var(--border);background:var(--bg2)}
.sidebar-header h1{font-size:16px;font-weight:700;color:var(--accent)}
.sidebar-header .sub{font-size:11px;color:var(--fg2);margin-top:2px}
.sidebar-tabs{display:flex;border-bottom:1px solid var(--border)}
.sidebar-tab{flex:1;padding:10px;text-align:center;cursor:pointer;font-size:12px;color:var(--fg2);border-bottom:2px solid transparent;transition:all .15s}
.sidebar-tab:hover{color:var(--fg);background:rgba(255,255,255,.03)}
.sidebar-tab.active{color:var(--accent);border-bottom-color:var(--accent)}
.sidebar-content{flex:1;overflow-y:auto;padding:12px}

/* ===== Chat Header ===== */
.chat-header{padding:12px 20px;background:var(--bg2);border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;flex-shrink:0}
.chat-header .title{font-size:14px;font-weight:600}
.chat-header .badge{font-size:11px;padding:2px 8px;border-radius:4px;background:var(--bg3);color:var(--fg2)}

/* ===== Messages ===== */
.messages{flex:1;overflow-y:auto;padding:16px 20px}
.msg{margin-bottom:16px;display:flex;gap:10px}
.msg.user{flex-direction:row-reverse}
.avatar{width:30px;height:30px;border-radius:7px;display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700;flex-shrink:0}
.msg.user .avatar{background:var(--accent)}
.msg.assistant .avatar{background:var(--accent2)}
.bubble{max-width:78%;padding:10px 14px;border-radius:10px;line-height:1.6;font-size:13px;white-space:pre-wrap;word-break:break-word}
.msg.user .bubble{background:var(--accent);color:#fff;border-bottom-right-radius:3px}
.msg.assistant .bubble{background:var(--bg2);border:1px solid var(--border);color:var(--fg);border-bottom-left-radius:3px}

/* ===== Action Log (Right Panel, enhanced) ===== */
.action-item{margin-bottom:8px;border-radius:var(--radius);overflow:hidden;border:1px solid var(--border)}
.action-header{display:flex;align-items:center;gap:8px;padding:8px 12px;background:rgba(59,130,246,.06);cursor:pointer;font-size:12px;transition:background .15s}
.action-header:hover{background:rgba(59,130,246,.12)}
.action-header .icon{width:20px;height:20px;border-radius:4px;display:flex;align-items:center;justify-content:center;font-size:11px;flex-shrink:0}
.action-header .icon.execute_code{background:var(--accent);color:#fff}
.action-header .icon.write_file{background:var(--green);color:#fff}
.action-header .icon.read_file{background:var(--fg2);color:#fff}
.action-header .icon.install_packages{background:var(--orange);color:#fff}
.action-header .name{font-weight:600;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.action-header .time{color:var(--fg2);font-size:11px;flex-shrink:0}
.action-header .arrow{color:var(--fg2);font-size:10px;transition:transform .2s;flex-shrink:0}
.action-header .arrow.open{transform:rotate(180deg)}
.action-body{display:none;padding:0;border-top:1px solid var(--border)}
.action-body.open{display:block}
.action-body .section{padding:8px 12px}
.action-body .section+.section{border-top:1px solid rgba(255,255,255,.05)}
.action-body .section-label{color:var(--fg2);font-size:11px;margin-bottom:4px;font-weight:600}
.action-body pre{background:rgba(0,0,0,.35);padding:8px;border-radius:4px;font-size:11px;overflow-x:auto;margin:0;line-height:1.5}
.action-body .status-badge{display:inline-block;padding:2px 8px;border-radius:3px;font-size:11px;font-weight:600}
.action-body .status-badge.running{background:rgba(59,130,246,.2);color:var(--accent)}
.action-body .status-badge.done{background:rgba(34,197,94,.15);color:var(--green)}
.action-body .status-badge.error{background:rgba(239,68,68,.15);color:var(--red)}

/* ===== Action summary bar ===== */
.action-summary{padding:8px 12px;background:rgba(59,130,246,.04);border-bottom:1px solid var(--border);font-size:12px;display:flex;gap:16px;flex-shrink:0}
.action-summary .stat{display:flex;align-items:center;gap:4px}
.action-summary .num{font-weight:700;color:var(--accent)}
.action-summary .label{color:var(--fg2)}

/* ===== Thinking Indicator ===== */
.thinking-indicator{display:flex;align-items:center;gap:6px;padding:10px 14px;color:var(--fg2);font-size:12px}
.thinking-indicator .dots{display:flex;gap:3px}
.thinking-indicator .dot{width:6px;height:6px;background:var(--fg2);border-radius:50%;animation:pulse 1.2s infinite}
.thinking-indicator .dot:nth-child(2){animation-delay:.2s}
.thinking-indicator .dot:nth-child(3){animation-delay:.4s}
@keyframes pulse{0%,80%,100%{opacity:.3;transform:scale(.8)}40%{opacity:1;transform:scale(1.2)}}

/* ===== Input ===== */
.input-area{padding:12px 20px;background:var(--bg2);border-top:1px solid var(--border);flex-shrink:0}
.form{display:flex;gap:10px}
.input{flex:1;padding:10px 14px;border-radius:var(--radius);border:1px solid var(--border);background:var(--bg);color:var(--fg);font-size:13px;font-family:var(--font);outline:none;transition:border-color .15s}
.input:focus{border-color:var(--accent)}
.send-btn{padding:10px 20px;border-radius:var(--radius);border:none;background:var(--accent);color:#fff;font-size:13px;cursor:pointer;transition:background .15s;font-family:var(--font);flex-shrink:0}
.send-btn:hover{background:#2563eb}
.send-btn:disabled{opacity:.5;cursor:not-allowed}

/* ===== Right Panel ===== */
.panel-tabs{display:flex;border-bottom:1px solid var(--border);flex-shrink:0}
.panel-tab{flex:1;padding:10px;text-align:center;cursor:pointer;font-size:12px;color:var(--fg2);border-bottom:2px solid transparent;transition:all .15s}
.panel-tab:hover{color:var(--fg);background:rgba(255,255,255,.03)}
.panel-tab.active{color:var(--accent);border-bottom-color:var(--accent)}
.panel-content{flex:1;overflow-y:auto;padding:12px}

/* ===== Actions Log ===== */
.action-item{padding:8px 10px;margin-bottom:6px;border-radius:6px;border:1px solid var(--border);font-size:12px}
.action-item .action-name{color:var(--accent);font-weight:600}
.action-item .action-time{color:var(--fg2);font-size:11px;float:right}
.action-item .action-detail{margin-top:4px;color:var(--fg2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.action-item.expandable{cursor:pointer}
.action-item.expandable:hover{background:rgba(255,255,255,.03)}

/* ===== File Explorer ===== */
.file-item{display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:4px;cursor:pointer;font-size:12px;transition:background .1s}
.file-item:hover{background:rgba(255,255,255,.05)}
.file-item .icon{flex-shrink:0;font-size:14px}
.file-item .name{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.file-item .size{color:var(--fg2);font-size:11px;flex-shrink:0}
.file-preview{background:rgba(0,0,0,.3);border-radius:4px;padding:8px;margin:4px 0 8px 16px;font-size:11px;max-height:200px;overflow:auto}
.file-preview pre{margin:0;white-space:pre-wrap;word-break:break-all}

/* ===== File Created Notice ===== */
.file-notice {
  display:flex;align-items:center;gap:10px;padding:10px 14px;
  margin:6px 0 6px 40px;
  background:linear-gradient(135deg,rgba(46,191,114,0.12),rgba(46,191,114,0.05));
  border:1px solid rgba(46,191,114,0.3);border-radius:var(--radius);font-size:13px;
  animation:fadeIn 0.3s ease
}
.file-notice .icon{font-size:16px}
.file-notice .label{color:var(--green);font-weight:600;flex-shrink:0}
.file-notice .path{
  flex:1;font-family:var(--mono);font-size:12px;color:var(--accent);cursor:pointer;
  padding:2px 8px;background:rgba(99,102,241,0.1);border-radius:4px;word-break:break-all;
  transition:background 0.2s
}
.file-notice .path:hover{background:rgba(99,102,241,0.25)}
.file-notice .hint{color:var(--fg2);font-size:11px;flex-shrink:0}
@keyframes fadeIn{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:translateY(0)}}

/* ===== Sandbox Status ===== */
.sandbox-info{padding:8px 10px;margin-bottom:8px;border-radius:6px;border:1px solid var(--border);font-size:12px}
.sandbox-info .status-label{display:flex;align-items:center;gap:6px}
.sandbox-info .dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.sandbox-info .dot.running{background:var(--green)}
.sandbox-info .dot.stopped{background:var(--red)}
.sandbox-info .dot.error{background:var(--orange)}

/* ===== Skill List ===== */
.skill-item{padding:8px 10px;margin-bottom:6px;border-radius:6px;border:1px solid var(--border);font-size:12px;cursor:pointer;transition:background .1s}
.skill-item:hover{background:rgba(255,255,255,.03)}
.skill-item .name{color:var(--accent2);font-weight:600}
.skill-item .preview{color:var(--fg2);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

/* ===== Scrollbar ===== */
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--bg3);border-radius:3px}
::-webkit-scrollbar-thumb:hover{background:#475569}

/* ===== Cursor for sandbox action ===== */
.sandbox-file-created{color:var(--green)}
.sandbox-file-modified{color:var(--orange)}
</style>
</head>
<body>
<div class="app" id="app">
  <!-- Left Sidebar -->
  <div class="sidebar">
    <div class="sidebar-header">
      <h1>🔒 SafeNano</h1>
      <div class="sub">安全 AI 助手 · v0.1.0</div>
    </div>
    <div class="sidebar-tabs">
      <div class="sidebar-tab active" data-tab="history" onclick="switchSidebar('history')">历史</div>
      <div class="sidebar-tab" data-tab="skills" onclick="switchSidebar('skills')">技能</div>
    </div>
    <div class="sidebar-content" id="sidebar-history">
      <div style="color:var(--fg2);font-size:12px;text-align:center;padding:20px">暂无历史会话</div>
    </div>
    <div class="sidebar-content" id="sidebar-skills" style="display:none">
      <div id="skill-list"></div>
    </div>
  </div>

  <!-- Main Chat -->
  <div class="main">
    <div class="chat-header">
      <span class="title" id="session-title">新对话</span>
      <span class="badge" id="sandbox-badge">沙箱就绪</span>
    </div>
    <div class="messages" id="messages"></div>
    <div class="input-area">
      <form class="form" id="form" action="javascript:void(0)">
        <input class="input" id="input" type="text" placeholder="输入消息...（支持 /skills/技能名 调用技能）" autocomplete="off" autofocus>
        <button class="send-btn" type="submit" id="send-btn">发送</button>
      </form>
    </div>
  </div>

  <!-- Right Panel -->
  <div class="panel-right">
    <div class="panel-tabs">
      <div class="panel-tab active" data-panel="actions" onclick="switchPanel('actions')">动作日志</div>
      <div class="panel-tab" data-panel="sandbox" onclick="switchPanel('sandbox')">沙箱文件</div>
    </div>
    <div class="panel-content" id="panel-actions">
      <div style="color:var(--fg2);font-size:12px;text-align:center;padding:20px" id="actions-empty">等待 Agent 执行动作...</div>
    </div>
    <div class="panel-content" id="panel-sandbox" style="display:none">
      <div id="sandbox-status"></div>
      <div id="sandbox-files"></div>
    </div>
  </div>
</div>

<script>
// ===== State =====
const state = {
  sessionId: localStorage.getItem('safenano_session_id') || crypto.randomUUID(),
  token: localStorage.getItem('safenano_token') || '',
  messages: [],
  actions: [],
  sandboxId: null,
  sending: false,
  skills: [],
};

// ===== Auth =====
async function login() {
  try {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({username: 'demo', password: 'demo123'}),
    });
    if (res.ok) {
      const data = await res.json();
      state.token = data.access_token;
      localStorage.setItem('safenano_token', data.token);
      return true;
    }
  } catch(e) {}
  return false;
}

function authHeaders() {
  const h = {'Content-Type': 'application/json'};
  if (state.token) h['Authorization'] = 'Bearer ' + state.token;
  return h;
}

// ===== SSE Chat =====
let currentRound = 0;
let assistantBubbleCreated = false;

async function sendMessage(msg) {
  if (state.sending) return;
  state.sending = true;
  document.getElementById('send-btn').disabled = true;

  // New round: reset bubble creation flag
  currentRound++;
  assistantBubbleCreated = false;

  appendMessage('user', msg);
  state.messages.push({role: 'user', content: msg});

  // Authentication
  await login();

  const thinkingDiv = document.createElement('div');
  thinkingDiv.className = 'msg assistant';
  thinkingDiv.id = 'thinking';
  thinkingDiv.innerHTML = '<div class="avatar">AI</div><div class="thinking-indicator"><span>思考中</span><span class="dots"><span class="dot"></span><span class="dot"></span><span class="dot"></span></span></div>';
  document.getElementById('messages').appendChild(thinkingDiv);

  try {
    const params = new URLSearchParams({message: msg});
    const res = await fetch(`/api/chat/${state.sessionId}/stream?${params}`, {
      headers: authHeaders(),
    });

    if (!res.ok) throw new Error('HTTP ' + res.status);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let assistantContent = '';
    let currentToolCall = null;

    while (true) {
      const {done, value} = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, {stream: true});
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        if (!line.startsWith('data: ')) continue;
        try {
          const event = JSON.parse(line.slice(6));
          handleEvent(event, assistantContent);
          if (event.type === 'text') {
            assistantContent += event.content || '';
          }
        } catch(e) {}
      }
    }

    // Process remaining buffer
    if (buffer.startsWith('data: ')) {
      try {
        const event = JSON.parse(buffer.slice(6));
        handleEvent(event, assistantContent);
        if (event.type === 'text') {
          assistantContent += event.content || '';
        }
      } catch(e) {}
    }

    state.messages.push({role: 'assistant', content: assistantContent});
  } catch(e) {
    const thinking = document.getElementById('thinking');
    if (thinking) {
      thinking.innerHTML = '<div class="avatar">AI</div><div class="bubble" style="color:var(--red)">连接错误: ' + e.message + '</div>';
    }
  }

  removeThinking();
  state.sending = false;
  document.getElementById('send-btn').disabled = false;
}

function handleEvent(event, fullContent) {
  removeThinking();

  switch (event.type) {
    case 'text':
      updateAssistantBubble(fullContent + (event.content || ''));
      break;

    case 'tool_call':
      addAction(event.name, event.args, event.id, 'start');
      break;

    case 'tool_result':
      updateAction(event.name, event.result, 'done');
      break;

    case 'sandbox_started':
      state.sandboxId = event.sandbox_id;
      document.getElementById('sandbox-badge').textContent = '🛡️ 沙箱 ' + event.sandbox_id.slice(0, 8);
      refreshSandboxFiles();
      break;

    case 'sandbox_file':
      addFileNotification(event);
      refreshSandboxFiles();
      break;

    case 'user_message':
      break;

    case 'done':
      updateSummaryBar();
      break;
  }
}

function removeThinking() {
  const el = document.getElementById('thinking');
  if (el) el.remove();
}

function updateAssistantBubble(text) {
  const parent = document.getElementById('messages');
  if (!assistantBubbleCreated) {
    // First text event of this round → create a brand new bubble
    const div = document.createElement('div');
    div.className = 'msg assistant';
    div.innerHTML = '<div class="avatar">AI</div><div class="bubble"></div>';
    parent.appendChild(div);
    assistantBubbleCreated = true;
  }
  // Update the last assistant bubble (always the one we just created)
  const all = parent.querySelectorAll('.msg.assistant:not(#thinking) .bubble');
  const bubble = all[all.length - 1];
  if (bubble) bubble.textContent = text;
  parent.scrollTop = parent.scrollHeight;
}

// ===== File Created Notification =====
const shownFiles = new Set();

function addFileNotification(event) {
  const absPath = event.abs_path || '';
  if (!absPath || shownFiles.has(absPath)) return;
  shownFiles.add(absPath);

  // Show in chat area as a visible card
  const parent = document.getElementById('messages');
  const div = document.createElement('div');
  div.className = 'file-notice';
  const relPath = event.path || '';
  div.innerHTML = `
    <span class="icon">📄</span>
    <span class="label">文件已创建</span>
    <code class="path" onclick="navigator.clipboard.writeText('${absPath.replace(/'/g, "\\'")}')" title="点击复制路径">${absPath}</code>
    <span class="hint">${relPath ? relPath : ''}</span>
  `;
  parent.appendChild(div);
  parent.scrollTop = parent.scrollHeight;

  // Also update action log for this file
  const container = document.getElementById('panel-actions');
  // Find the last action item (should be the write_file)
  const items = container.querySelectorAll('.action-item');
  const last = items[items.length - 1];
  if (last) {
    const detail = last.querySelector('.section-label');
    if (detail && detail.textContent.includes('结果')) {
      const resultPre = last.querySelector('pre');
      if (resultPre) resultPre.textContent = '文件已创建: ' + absPath;
    }
  }
}

// ===== Actions Log (Right Panel - Enhanced) =====
let actionCounters = {execute_code: 0, write_file: 0, read_file: 0, install_packages: 0, other: 0};

function addAction(name, args, id, status) {
  const container = document.getElementById('panel-actions');
  const empty = document.getElementById('actions-empty');
  if (empty) empty.style.display = 'none';

  // Track counter
  const cat = actionCounters[name] !== undefined ? name : 'other';
  actionCounters[cat]++;

  const now = new Date().toLocaleTimeString();
  const icons = {execute_code: '▶', write_file: '📝', read_file: '📖', install_packages: '📦'};
  const icon = icons[name] || '⚡';
  const iconClass = ['execute_code','write_file','read_file','install_packages'].includes(name) ? name : 'execute_code';
  const argsStr = JSON.stringify(args, null, 2);

  const div = document.createElement('div');
  div.className = 'action-item';
  div.id = 'action-' + id;
  div.dataset.status = status;

  div.innerHTML = `
    <div class="action-header" onclick="toggleAction('${id}')">
      <span class="icon ${iconClass}">${icon}</span>
      <span class="name">${name}</span>
      <span class="time">${now}</span>
      <span class="arrow" id="arrow-${id}">▾</span>
    </div>
    <div class="action-body" id="action-body-${id}">
      <div class="section">
        <div class="section-label">⚙️ 参数</div>
        <pre>${escapeHtml(argsStr)}</pre>
      </div>
      <div class="section" id="action-result-section-${id}" style="display:none">
        <div class="section-label" id="result-label-${id}">✅ 结果</div>
        <pre id="action-result-${id}"></pre>
      </div>
    </div>
  `;

  container.appendChild(div);
  container.scrollTop = container.scrollHeight;
}

function toggleAction(id) {
  const body = document.getElementById('action-body-' + id);
  const arrow = document.getElementById('arrow-' + id);
  if (!body) return;
  body.classList.toggle('open');
  if (arrow) arrow.classList.toggle('open');
}

function updateAction(name, result, status) {
  // Find last action-item that matches status='start'
  const items = document.querySelectorAll('.action-item[data-status="start"]');
  const last = items[items.length - 1];
  if (!last) return;

  last.dataset.status = status;

  const id = last.id.replace('action-', '');
  const section = document.getElementById('action-result-section-' + id);
  const resultPre = document.getElementById('action-result-' + id);
  const label = document.getElementById('result-label-' + id);
  if (!section || !resultPre) return;

  section.style.display = 'block';
  const text = typeof result === 'string' ? result : JSON.stringify(result, null, 2);
  resultPre.textContent = text.slice(0, 5000);

  if (status === 'done') {
    const icon = last.querySelector('.icon');
    if (icon) icon.style.background = 'var(--green)';
    label.textContent = '✅ 执行成功';
  } else if (status === 'error') {
    label.textContent = '❌ 执行失败';
  }

  // Auto-open the first time
  const body = document.getElementById('action-body-' + id);
  if (body) body.classList.add('open');
  const arrow = document.getElementById('arrow-' + id);
  if (arrow) arrow.classList.add('open');

  updateSummaryBar();
}

function updateSummaryBar() {
  const container = document.getElementById('panel-actions');
  let bar = document.getElementById('action-summary-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'action-summary-bar';
    bar.className = 'action-summary';
    container.parentNode.insertBefore(bar, container);
  }

  const total = Object.values(actionCounters).reduce((a, b) => a + b, 0);
  bar.innerHTML = Object.entries(actionCounters)
    .filter(([_, c]) => c > 0)
    .map(([k, c]) => `<span class="stat"><span class="num">${c}</span><span class="label">${k.replace('_', '·')}</span></span>`)
    .join('') + `<span style="margin-left:auto;color:var(--fg2)">共 ${total} 个动作</span>`;
}

// ===== Sandbox File Explorer =====
async function refreshSandboxFiles() {
  if (!state.sessionId) return;
  try {
    const res = await fetch(`/api/sandbox/${state.sessionId}/files`, {headers: authHeaders()});
    if (!res.ok) return;
    const data = await res.json();
    renderSandboxFiles(data.files || []);
  } catch(e) {}
}

async function readSandboxFile(path) {
  try {
    const res = await fetch(`/api/sandbox/${state.sessionId}/files/${path}`, {headers: authHeaders()});
    if (!res.ok) return '（读取失败）';
    const data = await res.json();
    return data.content || '';
  } catch(e) {
    return '（读取失败: ' + e.message + '）';
  }
}

function renderSandboxFiles(files) {
  const container = document.getElementById('sandbox-files');
  if (!files.length) {
    container.innerHTML = '<div style="color:var(--fg2);font-size:12px;text-align:center;padding:20px">沙箱中暂无文件</div>';
    return;
  }

  let html = '';
  for (const f of files) {
    const icon = f.type === 'dir' ? '📁' : '📄';
    const size = f.size > 1024 ? (f.size / 1024).toFixed(1) + 'KB' : f.size + 'B';
    html += '<div class="file-item" onclick="showFilePreview(\'' + f.path + '\', this)">';
    html += '<span class="icon">' + icon + '</span>';
    html += '<span class="name">' + f.name + '</span>';
    html += '<span class="size">' + size + '</span>';
    html += '</div>';
    html += '<div class="file-preview" id="preview-' + f.path.replace(/[^a-zA-Z0-9]/g, '_') + '" style="display:none"></div>';
  }
  container.innerHTML = html;
}

async function showFilePreview(path, el) {
  const previewId = 'preview-' + path.replace(/[^a-zA-Z0-9]/g, '_');
  const preview = document.getElementById(previewId);
  if (!preview) return;

  if (preview.style.display === 'block') {
    preview.style.display = 'none';
    return;
  }

  preview.style.display = 'block';
  preview.textContent = '加载中...';
  const content = await readSandboxFile(path);
  preview.innerHTML = '<pre>' + escapeHtml(content.slice(0, 2000)) + '</pre>';
}

// ===== Skills =====
async function loadSkills() {
  try {
    const res = await fetch('/api/skills', {headers: authHeaders()});
    if (!res.ok) return;
    const data = await res.json();
    state.skills = data.skills || [];
    renderSkills();
  } catch(e) {}
}

function renderSkills() {
  const container = document.getElementById('skill-list');
  if (!state.skills.length) {
    container.innerHTML = '<div style="color:var(--fg2);font-size:12px;text-align:center;padding:20px">暂无可用技能<br><span style="font-size:11px">技能放在 ~/.hermes/skills/ 下</span></div>';
    return;
  }

  let html = '';
  for (const s of state.skills) {
    const preview = s.meta_preview ? s.meta_preview.replace(/^[-#\s]*/, '').slice(0, 80) : '（无描述）';
    html += '<div class="skill-item" onclick="runSkill(\'' + s.name + '\')">';
    html += '<div class="name">🧠 ' + s.name + '</div>';
    html += '<div class="preview">' + escapeHtml(preview) + '</div>';
    html += '</div>';
  }
  container.innerHTML = html;
}

async function runSkill(name) {
  document.getElementById('input').value = '/skills/' + name + ' 帮我执行这个技能';
  document.getElementById('form').dispatchEvent(new Event('submit'));
}

// ===== Sidebar Tabs =====
function switchSidebar(tab) {
  document.querySelectorAll('.sidebar-tab').forEach(t => t.classList.toggle('active', t.dataset.tab === tab));
  document.getElementById('sidebar-history').style.display = tab === 'history' ? 'block' : 'none';
  document.getElementById('sidebar-skills').style.display = tab === 'skills' ? 'block' : 'none';
}

// ===== Right Panel Tabs =====
function switchPanel(tab) {
  document.querySelectorAll('.panel-tab').forEach(t => t.classList.toggle('active', t.dataset.panel === tab));
  document.getElementById('panel-actions').style.display = tab === 'actions' ? 'block' : 'none';
  document.getElementById('panel-sandbox').style.display = tab === 'sandbox' ? 'block' : 'none';
}

// ===== Helpers =====
function appendMessage(role, content) {
  const div = document.createElement('div');
  div.className = 'msg ' + role;
  div.innerHTML = '<div class="avatar">' + (role === 'user' ? 'U' : 'AI') + '</div><div class="bubble">' + escapeHtml(content) + '</div>';
  document.getElementById('messages').appendChild(div);
  document.getElementById('messages').scrollTop = document.getElementById('messages').scrollHeight;
}

function escapeHtml(str) {
  if (!str) return '';
  const div = document.createElement('div');
  div.textContent = str;
  return div.innerHTML;
}

// ===== Form Submit =====
document.getElementById('form').onsubmit = () => {
  const input = document.getElementById('input');
  const msg = input.value.trim();
  if (!msg) return;
  input.value = '';
  sendMessage(msg);
};

// ===== Init =====
(async function init() {
  await login();
  loadSkills();

  // Check sandbox status
  try {
    const res = await fetch('/api/sandbox/status', {headers: authHeaders()});
    if (res.ok) {
      const data = await res.json();
      if (data.active) {
        state.sandboxId = data.sandbox_id;
        document.getElementById('sandbox-badge').textContent = '🛡️ ' + data.status;
      }
    }
  } catch(e) {}

  // Keyboard shortcut: Ctrl+Enter to send
  document.getElementById('input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      document.getElementById('form').dispatchEvent(new Event('submit'));
    }
  });
})();
</script>
</body>
</html>
"""


@router.get("/chat", response_class=HTMLResponse)
async def chat_page():
    """全功能 Chat UI 页面"""
    return _UI_HTML
