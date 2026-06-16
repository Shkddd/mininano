# SafeNano 🛡️

**企业级安全 Agent 平台** — 沙箱隔离 · 可配 LLM · 审批管控

基于 OpenSandbox 设计理念，专为企业场景打造的 AI Agent 平台。

## 架构总览

```
┌──────────────┐     ┌──────────────┐     ┌──────────────┐
│   Web UI     │     │    CLI       │     │  Telegram    │
│  (FastAPI)   │     │  (Rich)      │     │  (可选)      │
└──────┬───────┘     └──────┬───────┘     └──────┬───────┘
       │                    │                    │
       └────────────────────┼────────────────────┘
                            │
                    ┌───────┴────────┐
                    │   Agent 编排器  │
                    │  (对话循环+T&E) │
                    └───────┬────────┘
                            │
          ┌─────────────────┼─────────────────┐
          │                 │                 │
   ┌──────┴──────┐  ┌──────┴──────┐  ┌──────┴──────┐
   │ LLM 提供者  │  │ Sandbox 沙箱│  │  安全管控    │
   │ vLLM/DS/... │  │ Docker 隔离 │  │ RBAC/审计/审批│
   └─────────────┘  └─────────────┘  └─────────────┘
```

## 核心特性

| 特性 | 说明 |
|------|------|
| **🔒 沙箱隔离** | 每个会话独立 Docker 容器，资源限制、网络隔离、无特权 |
| **🤖 可配 LLM** | 任意 OpenAI 兼容 API：vLLM、DeepSeek、OpenAI、Ollama... |
| **👥 RBAC** | admin / operator / member / auditor 四级角色 |
| **📋 审批流** | 敏感操作（代码执行、部署、删除）需审批 |
| **📝 审计日志** | 所有操作结构化记录，自动 PII 脱敏 |
| **🚦 速率控制** | 每分钟请求限制 + 每日 Token 配额 |
| **🌐 多平台** | Web Chat UI、CLI、REST API、WebSocket |

## 快速开始

### 1. 安装

```bash
# 克隆项目
cd ~/safenano

# 创建虚拟环境
python3 -m venv .venv
source .venv/bin/activate

# 安装
pip install -e .
```

### 2. 配置 LLM

编辑 `config.yaml`，指向你的 vLLM 服务：

```yaml
llm:
  default_provider: "vllm"
  providers:
    vllm:
      type: openai_compatible
      base_url: "http://localhost:8001/v1"  # 你的 vLLM 地址
      api_key: "not-needed"
      model: "deepseek-chat"
```

或用 DeepSeek 官方 API：

```yaml
    deepseek_api:
      type: openai_compatible
      base_url: "https://api.deepseek.com"
      api_key: "${DEEPSEEK_API_KEY}"   # 设环境变量
      model: "deepseek-chat"
```

### 3. 启动

**CLI 模式：**
```bash
safenano chat
```

**Web 服务：**
```bash
safenano serve
# 或
python -m safenano.main serve
```

打开 http://localhost:8000/api/chat

### 4. 使用 Docker 沙箱

确保本地有 Docker 环境：

```bash
# 测试沙箱执行
safenano chat --sandbox docker
```

## 项目结构

```
safenano/
├── config.yaml                    # 配置文件
├── docker-compose.yaml            # 完整编排（含 vLLM）
├── Dockerfile
├── src/safenano/
│   ├── main.py                    # 入口
│   ├── config.py                  # 配置管理（YAML + 环境变量）
│   ├── server.py                  # FastAPI Web 服务
│   ├── db/
│   │   ├── models.py              # SQLAlchemy ORM 模型
│   ├── security/
│   │   ├── auth.py                # JWT + BCrypt + RBAC
│   │   ├── audit.py               # 审计日志 + PII 脱敏
│   │   └── approval.py            # 审批流
│   ├── sandbox/
│   │   └── docker_sandbox.py      # Docker 沙箱运行时
│   ├── llm/
│   │   └── provider.py            # LLM 提供者抽象层
│   ├── agent/
│   │   └── orchestrator.py        # Agent 编排器 + 工具注册
│   └── gateway/
│       ├── cli.py                 # CLI 交互界面 (Rich)
│       └── web.py                 # Web API + Chat UI
```

## 使用 vLLM + DeepSeek

```bash
# 用 Docker 启动 vLLM（需 GPU）
docker compose --profile gpu up vllm

# 验证
curl http://localhost:8001/v1/models
```

## 安全模型

```
请求 → 认证(JWT) → RBAC检查 → 审批检查 → [沙箱执行] → 审计记录
                                        ↓
                                  Docker 隔离容器
                                  · 无网络（默认）
                                  · 512MB 内存限制
                                  · 1 CPU 核心
                                  · no-new-privileges
                                  · 全部 cap_drop
```

## API

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/auth/login` | 登录获取 JWT |
| POST | `/api/auth/register` | 注册用户 |
| POST | `/api/sessions` | 创建会话 |
| POST | `/api/chat/{id}` | 发送消息 |
| GET | `/api/chat/{id}/stream` | 流式 SSE 聊天 |
| WS | `/api/ws/{id}` | WebSocket 聊天 |
| GET | `/api/admin/audit-logs` | 审计日志（admin/auditor） |
| GET | `/api/health` | 健康检查 |
