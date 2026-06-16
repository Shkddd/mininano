"""容器沙箱执行环境 — Docker 隔离 + 资源管控"""

from __future__ import annotations

import io
import os
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from dataclasses import dataclass, field

from safenano.config import get_config


# ---------------------------------------------------------------------------
# 数据类型
# ---------------------------------------------------------------------------

@dataclass
class SandboxFile:
    path: str
    content: str
    mode: int = 0o644


@dataclass
class SandboxResult:
    success: bool
    stdout: str
    stderr: str
    exit_code: int
    files: List[SandboxFile] = field(default_factory=list)
    execution_time: float = 0.0
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Sandbox Base
# ---------------------------------------------------------------------------

class SandboxRuntime:
    """沙箱运行时基类"""

    name: str = "base"

    async def start(self, session_id: str, image: str | None = None,
                    network_enabled: bool = False,
                    memory_limit: str = "512m",
                    cpu_limit: float = 1.0) -> str:
        """启动沙箱容器，返回 sandbox_id"""
        raise NotImplementedError

    async def execute_code(self, sandbox_id: str, code: str,
                           language: str = "python",
                           timeout: int = 60) -> SandboxResult:
        """在沙箱中执行代码"""
        raise NotImplementedError

    async def write_file(self, sandbox_id: str, path: str, content: str) -> Tuple[bool, str]:
        """写入文件到沙箱，返回 (成功与否, 绝对路径)"""
        raise NotImplementedError

    async def read_file(self, sandbox_id: str, path: str) -> Optional[str]:
        """从沙箱读取文件"""
        raise NotImplementedError

    async def install_packages(self, sandbox_id: str, packages: List[str]) -> SandboxResult:
        """在沙箱中安装包"""
        raise NotImplementedError

    async def stop(self, sandbox_id: str) -> bool:
        """停止沙箱"""
        raise NotImplementedError

    async def get_status(self, sandbox_id: str) -> str:
        """获取沙箱状态"""
        raise NotImplementedError

    async def list_files(self, sandbox_id: str, path: str = "") -> List[str]:
        """列出沙箱中的文件"""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Docker 实现
# ---------------------------------------------------------------------------

class DockerSandbox(SandboxRuntime):
    """Docker 容器沙箱"""

    name = "docker"

    def __init__(self):
        self._containers: Dict[str, Any] = {}

    async def start(self, session_id: str, image: str | None = None,
                    network_enabled: bool = False,
                    memory_limit: str = "512m",
                    cpu_limit: float = 1.0) -> str:
        try:
            import docker
        except ImportError:
            raise RuntimeError("需要安装 docker 包: pip install docker")

        cfg = get_config().sandbox.runtimes.docker
        img = image or cfg.default_image

        client = docker.from_env()
        container = client.containers.run(
            image=img,
            command="tail -f /dev/null",  # 保持运行
            detach=True,
            network_disabled=not network_enabled,
            mem_limit=memory_limit or cfg.memory_limit,
            nano_cpus=int((cpu_limit or cfg.cpu_limit) * 1e9),
            working_dir="/workspace",
            volumes={"/tmp/safenano": {"bind": "/tmp/safenano", "mode": "rw"}},
            security_opt=["no-new-privileges:true"],
            cap_drop=["ALL"],
            read_only=False,
            tmpfs={"/workspace": "size=100M,noexec"},
            auto_remove=True,
            labels={"safenano-session": session_id},
        )

        sandbox_id = container.id
        self._containers[sandbox_id] = container
        return sandbox_id

    async def execute_code(self, sandbox_id: str, code: str,
                           language: str = "python",
                           timeout: int = 60) -> SandboxResult:
        container = self._containers.get(sandbox_id)
        if not container:
            return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                 error="沙箱未找到或已停止")

        start = time.time()
        try:
            # 写入代码文件
            if language == "python":
                filename = "/workspace/script.py"
                self._put_file(container, filename, code.encode())
                exec_cmd = ["python", filename]
            elif language == "shell":
                filename = "/workspace/script.sh"
                self._put_file(container, filename, code.encode())
                exec_cmd = ["bash", filename]
            elif language == "javascript":
                filename = "/workspace/script.js"
                self._put_file(container, filename, code.encode())
                exec_cmd = ["node", filename]
            else:
                return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                     error=f"不支持的语言: {language}")

            exit_code, output = container.exec_run(
                cmd=exec_cmd,
                timeout=timeout,
                workdir="/workspace",
            )

            elapsed = time.time() - start
            stdout = output.decode("utf-8", errors="replace") if output else ""
            # Docker exec_run 返回 (exit_code, bytes) — stderr 也会合并在 output 中
            # 我们简单处理，把 output 当 stdout
            return SandboxResult(
                success=exit_code == 0,
                stdout=stdout,
                stderr="",
                exit_code=exit_code,
                execution_time=elapsed,
            )

        except Exception as e:
            elapsed = time.time() - start
            return SandboxResult(
                success=False, stdout="", stderr="",
                exit_code=-1, execution_time=elapsed,
                error=str(e),
            )

    async def write_file(self, sandbox_id: str, path: str, content: str) -> Tuple[bool, str]:
        container = self._containers.get(sandbox_id)
        if not container:
            return False, ""
        try:
            self._put_file(container, path, content.encode())
            return True, f"/workspace/{path.lstrip('/')}"
        except Exception:
            return False, ""

    async def read_file(self, sandbox_id: str, path: str) -> Optional[str]:
        container = self._containers.get(sandbox_id)
        if not container:
            return None
        try:
            data = self._get_file(container, path)
            return data.decode("utf-8", errors="replace")
        except Exception:
            return None

    async def install_packages(self, sandbox_id: str, packages: List[str]) -> SandboxResult:
        if not packages:
            return SandboxResult(success=True, stdout="", stderr="", exit_code=0)

        container = self._containers.get(sandbox_id)
        if not container:
            return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                 error="沙箱未找到")

        pip_cmd = ["pip", "install", "--no-cache-dir"] + packages
        exit_code, output = container.exec_run(cmd=pip_cmd, timeout=120)
        stdout = output.decode("utf-8", errors="replace") if output else ""
        return SandboxResult(
            success=exit_code == 0,
            stdout=stdout,
            stderr="",
            exit_code=exit_code,
        )

    async def stop(self, sandbox_id: str) -> bool:
        container = self._containers.pop(sandbox_id, None)
        if not container:
            return False
        try:
            container.stop(timeout=10)
            return True
        except Exception:
            return False

    async def get_status(self, sandbox_id: str) -> str:
        container = self._containers.get(sandbox_id)
        if not container:
            return "not_found"
        try:
            container.reload()
            return container.status
        except Exception:
            return "unknown"

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    def _put_file(self, container, path: str, data: bytes) -> None:
        """通过 tar archive 写入文件到容器"""
        parent = os.path.dirname(path)
        # 先保证目录存在
        container.exec_run(["mkdir", "-p", parent])

        tar_stream = io.BytesIO()
        with tarfile.open(fileobj=tar_stream, mode="w") as tar:
            info = tarfile.TarInfo(name=path.lstrip("/"))
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
        tar_stream.seek(0)
        container.put_archive("/", tar_stream)

    def _get_file(self, container, path: str) -> bytes:
        """从容器读取文件"""
        bits, _ = container.get_archive(path)
        tar_stream = io.BytesIO(b"".join(bits))
        with tarfile.open(fileobj=tar_stream, mode="r") as tar:
            member = tar.next()
            if member is None:
                raise FileNotFoundError(f"{path} 在容器中未找到")
            return tar.extractfile(member).read()


# ---------------------------------------------------------------------------
# 沙箱管理器
# ---------------------------------------------------------------------------

_runtimes: Dict[str, SandboxRuntime] = {}
_sandbox_sessions: Dict[str, str] = {}  # sandbox_id -> session_id


def init_sandbox() -> None:
    """初始化沙箱运行时"""
    from safenano.config import get_config
    cfg = get_config().sandbox

    if cfg.runtimes.docker.enabled:
        _runtimes["docker"] = DockerSandbox()

    if cfg.runtimes.local.enabled:
        try:
            from safenano.sandbox.local_sandbox import LocalSandbox
            _runtimes["local"] = LocalSandbox()
        except ImportError:
            pass


def get_sandbox(runtime: str | None = None) -> SandboxRuntime:
    """获取沙箱运行时实例"""
    if not _runtimes:
        init_sandbox()

    cfg = get_config().sandbox
    name = runtime or cfg.default_runtime
    if name not in _runtimes:
        raise RuntimeError(f"沙箱运行时不可用: {name}")
    return _runtimes[name]


def list_runtimes() -> List[str]:
    return list(_runtimes.keys())


def get_sandbox_for_session(sandbox_id: str) -> Optional[str]:
    return _sandbox_sessions.get(sandbox_id)
