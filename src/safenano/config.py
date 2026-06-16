"""全局配置管理 — YAML + 环境变量覆盖"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings


# ---------------------------------------------------------------------------
# 嵌套模型
# ---------------------------------------------------------------------------

class LLMModelConfig(BaseModel):
    name: str
    context_length: int = 32768
    supports_tools: bool = True
    supports_vision: bool = False


class LLMProviderConfig(BaseModel):
    type: str = "openai_compatible"
    base_url: str = "http://localhost:8001/v1"
    api_key: str = "not-needed"
    model: str = "deepseek-chat"
    models: List[LLMModelConfig] = []


class LLMConfig(BaseModel):
    default_provider: str = "vllm"
    providers: Dict[str, LLMProviderConfig] = {}


class DockerSandboxConfig(BaseModel):
    enabled: bool = True
    default_image: str = "python:3.11-slim"
    network_enabled: bool = False
    memory_limit: str = "512m"
    cpu_limit: float = 1.0
    timeout: int = 300
    max_file_size: int = 10 * 1024 * 1024


class LocalSandboxConfig(BaseModel):
    enabled: bool = False
    allowed_paths: List[str] = ["/tmp/safenano"]
    timeout: int = 60


class SandboxRuntimes(BaseModel):
    docker: DockerSandboxConfig = DockerSandboxConfig()
    local: LocalSandboxConfig = LocalSandboxConfig()


class SandboxConfig(BaseModel):
    default_runtime: str = "docker"
    runtimes: SandboxRuntimes = SandboxRuntimes()


class AuthConfig(BaseModel):
    enabled: bool = True
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7


class ApprovalConfig(BaseModel):
    enabled: bool = True
    require_for: List[str] = ["tool:execute_code"]
    auto_approve_domains: List[str] = []
    approval_timeout: int = 3600


class RateLimitConfig(BaseModel):
    enabled: bool = True
    requests_per_minute: int = 30
    tokens_per_day: int = 1_000_000


class AuditConfig(BaseModel):
    enabled: bool = True
    retention_days: int = 90
    log_to_file: bool = True
    log_to_db: bool = True


class PiiConfig(BaseModel):
    enabled: bool = True
    patterns: List[str] = ["email", "phone", "api_key"]
    redaction_string: str = "[REDACTED]"


class SecurityConfig(BaseModel):
    auth: AuthConfig = AuthConfig()
    approval: ApprovalConfig = ApprovalConfig()
    rate_limit: RateLimitConfig = RateLimitConfig()
    audit: AuditConfig = AuditConfig()
    pii: PiiConfig = PiiConfig()


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    workers: int = 2
    secret_key: str = "change-me-in-production"
    allowed_origins: List[str] = ["*"]


class DatabaseConfig(BaseModel):
    url: str = "sqlite+aiosqlite:///data/safenano.db"


class GatewayWebConfig(BaseModel):
    enabled: bool = True
    path: str = "/chat"


class GatewayTelegramConfig(BaseModel):
    enabled: bool = False
    token: str = ""


class GatewayCliConfig(BaseModel):
    enabled: bool = True


class GatewaysConfig(BaseModel):
    web: GatewayWebConfig = GatewayWebConfig()
    cli: GatewayCliConfig = GatewayCliConfig()
    telegram: GatewayTelegramConfig = GatewayTelegramConfig()


class LoggingConfig(BaseModel):
    level: str = "INFO"
    format: str = "json"
    output: List[str] = ["stdout", "file"]
    file: str = "data/logs/safenano.log"


class UserRoleConfig(BaseModel):
    permissions: List[str] = []


class UsersConfig(BaseModel):
    default_role: str = "member"
    roles: Dict[str, UserRoleConfig] = {
        "admin": UserRoleConfig(permissions=["*"]),
        "operator": UserRoleConfig(permissions=["session:*", "sandbox:read", "audit:read", "tools:execute"]),
        "member": UserRoleConfig(permissions=["session:own", "sandbox:execute", "tools:read"]),
        "auditor": UserRoleConfig(permissions=["audit:read", "session:read"]),
    }


# ---------------------------------------------------------------------------
# 顶层配置
# ---------------------------------------------------------------------------

class AppConfig(BaseModel):
    server: ServerConfig = ServerConfig()
    database: DatabaseConfig = DatabaseConfig()
    llm: LLMConfig = LLMConfig()
    sandbox: SandboxConfig = SandboxConfig()
    security: SecurityConfig = SecurityConfig()
    users: UsersConfig = UsersConfig()
    gateways: GatewaysConfig = GatewaysConfig()
    logging: LoggingConfig = LoggingConfig()


# ---------------------------------------------------------------------------
# 加载器
# ---------------------------------------------------------------------------

_CONFIG: Optional[AppConfig] = None


def load_config(path: str | None = None) -> AppConfig:
    """Load config from YAML file, then overlay env vars."""
    global _CONFIG

    # 0. 加载 .env 文件（支持环境变量替换）
    load_dotenv()

    # 1. 解析 YAML
    cfg_path = path or os.getenv("SAFENANO_CONFIG", "config.yaml")
    path_obj = Path(cfg_path)

    raw: Dict[str, Any] = {}
    if path_obj.exists():
        raw = yaml.safe_load(path_obj.read_text()) or {}

    _CONFIG = AppConfig(**raw)
    _apply_env_overrides(_CONFIG)
    return _CONFIG


def get_config() -> AppConfig:
    """获取已加载的配置（必须先调用 load_config）"""
    if _CONFIG is None:
        return load_config()
    return _CONFIG


def _apply_env_overrides(cfg: AppConfig) -> None:
    """环境变量覆盖：DEEPSEEK_API_KEY → llm.providers.deepseek_api.api_key"""
    # LLM provider API keys
    for name, provider in cfg.llm.providers.items():
        if provider.api_key.startswith("${") and provider.api_key.endswith("}"):
            env_key = provider.api_key[2:-1]
            provider.api_key = os.getenv(env_key, "")

    # Telegram token
    token = cfg.gateways.telegram.token
    if token.startswith("${") and token.endswith("}"):
        env_key = token[2:-1]
        cfg.gateways.telegram.token = os.getenv(env_key, "")

    # Server secret key
    if cfg.server.secret_key == "change-me-in-production":
        cfg.server.secret_key = os.getenv("SAFENANO_SECRET_KEY", "change-me-in-production")
