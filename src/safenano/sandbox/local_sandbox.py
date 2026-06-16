"""本地沙箱执行环境 — macOS 直接运行，无 Docker 依赖"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple
from safenano.sandbox.docker_sandbox import SandboxRuntime, SandboxResult, SandboxFile


# ---------------------------------------------------------------------------
# 本地沙箱实现
# ---------------------------------------------------------------------------

class LocalSandbox(SandboxRuntime):
    """直接在宿主机执行代码的沙箱（带路径隔离和超时限制）"""

    name = "local"

    def __init__(self):
        self._base_dir = Path.home() / ".safenano" / "sandboxes"
        self._base_dir.mkdir(parents=True, exist_ok=True)

    async def start(self, session_id: str, image: str | None = None,
                    network_enabled: bool = False,
                    memory_limit: str = "512m",
                    cpu_limit: float = 1.0) -> str:
        """创建或复用沙箱目录（基于 session_id，重启后仍存在）"""
        sandbox_dir = self._base_dir / f"sbox_{session_id}"
        sandbox_dir.mkdir(parents=True, exist_ok=True)

        sandbox_id = session_id
        return sandbox_id

    def _sandbox_dir(self, sandbox_id: str) -> str:
        """根据 sandbox_id 计算沙箱目录路径"""
        return str(self._base_dir / f"sbox_{sandbox_id}")

    async def execute_code(self, sandbox_id: str, code: str,
                           language: str = "python",
                           timeout: int = 60) -> SandboxResult:
        work_dir = self._sandbox_dir(sandbox_id)
        if not os.path.isdir(work_dir):
            return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                 error="沙箱未找到或已停止")

        start = time.time()
        try:
            # 映射语言到执行命令
            if language == "python":
                ext = ".py"
                cmd_prefix = [sys.executable]
            elif language == "shell":
                ext = ".bat" if sys.platform == "win32" else ".sh"
                cmd_prefix = ["cmd", "/c"] if sys.platform == "win32" else ["bash"]
            elif language == "javascript":
                ext = ".js"
                node = shutil.which("node")
                if not node:
                    return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                         error="未找到 node 可执行文件")
                cmd_prefix = [node]
            elif language == "ruby":
                ext = ".rb"
                ruby = shutil.which("ruby")
                if not ruby:
                    return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                         error="未找到 ruby 可执行文件")
                cmd_prefix = [ruby]
            else:
                return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                     error=f"不支持的语言: {language}")

            # 写入代码文件
            script_path = os.path.join(work_dir, f"script{ext}")
            with open(script_path, "w") as f:
                f.write(code)

            # 确保文件在 allowed_paths 内
            real_path = os.path.realpath(script_path)
            if not self._is_allowed(real_path):
                return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                     error="路径不在允许范围内")

            # 异步执行
            proc = await asyncio.create_subprocess_exec(
                *cmd_prefix, script_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=work_dir,
                env={**os.environ, "HOME": work_dir, "PYTHONUNBUFFERED": "1"},
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
                elapsed = time.time() - start
                return SandboxResult(
                    success=proc.returncode == 0,
                    stdout=stdout.decode("utf-8", errors="replace"),
                    stderr=stderr.decode("utf-8", errors="replace"),
                    exit_code=proc.returncode or 0,
                    execution_time=elapsed,
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                elapsed = time.time() - start
                return SandboxResult(
                    success=False, stdout="", stderr="",
                    exit_code=-1, execution_time=elapsed,
                    error=f"执行超时 ({timeout}s)",
                )

        except Exception as e:
            elapsed = time.time() - start
            return SandboxResult(
                success=False, stdout="", stderr="",
                exit_code=-1, execution_time=elapsed,
                error=str(e),
            )

    async def write_file(self, sandbox_id: str, path: str, content: str) -> Tuple[bool, str]:
        work_dir = self._sandbox_dir(sandbox_id)
        if not os.path.isdir(work_dir):
            return False, ""
        try:
            abs_path = os.path.join(work_dir, path.lstrip("/"))
            if not self._is_allowed(os.path.realpath(abs_path)):
                return False, ""
            os.makedirs(os.path.dirname(abs_path), exist_ok=True)
            with open(abs_path, "w") as f:
                f.write(content)
            return True, abs_path
        except Exception:
            return False, ""

    async def read_file(self, sandbox_id: str, path: str) -> Optional[str]:
        work_dir = self._sandbox_dir(sandbox_id)
        if not os.path.isdir(work_dir):
            return None
        try:
            abs_path = os.path.join(work_dir, path.lstrip("/"))
            if not self._is_allowed(os.path.realpath(abs_path)):
                return None
            with open(abs_path) as f:
                return f.read()
        except Exception:
            return None

    async def install_packages(self, sandbox_id: str, packages: List[str]) -> SandboxResult:
        if not packages:
            return SandboxResult(success=True, stdout="", stderr="", exit_code=0)

        work_dir = self._dirs.get(sandbox_id)
        if not work_dir:
            return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                 error="沙箱未找到")

        start = time.time()
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pip", "install", "--no-cache-dir", *packages,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "PIP_USER": "1",
                     "PYTHONUSERBASE": os.path.join(work_dir, ".local")},
            )

            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
                elapsed = time.time() - start
                return SandboxResult(
                    success=proc.returncode == 0,
                    stdout=stdout.decode("utf-8", errors="replace"),
                    stderr=stderr.decode("utf-8", errors="replace"),
                    exit_code=proc.returncode or 0,
                    execution_time=elapsed,
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                     error="pip 安装超时")

        except Exception as e:
            return SandboxResult(success=False, stdout="", stderr="", exit_code=-1,
                                 error=str(e))

    async def stop(self, sandbox_id: str) -> bool:
        work_dir = self._sandbox_dir(sandbox_id)
        if not os.path.isdir(work_dir):
            return True  # 已经没有目录了，算成功
        try:
            shutil.rmtree(work_dir, ignore_errors=True)
            return True
        except Exception:
            return False

    async def get_status(self, sandbox_id: str) -> str:
        work_dir = self._sandbox_dir(sandbox_id)
        if os.path.isdir(work_dir):
            return "running"
        return "not_found"

    async def list_files(self, sandbox_id: str, subpath: str = "") -> List[Dict[str, Any]]:
        """列出沙箱中的文件/目录树"""
        work_dir = self._sandbox_dir(sandbox_id)
        if not os.path.isdir(work_dir):
            return []
        try:
            target = os.path.join(work_dir, subpath.lstrip("/")) if subpath else work_dir
            if not self._is_allowed(os.path.realpath(target)):
                return []
            if not os.path.isdir(target):
                return []
            results = []
            for name in sorted(os.listdir(target)):
                full = os.path.join(target, name)
                stat = os.stat(full)
                results.append({
                    "name": name,
                    "path": os.path.relpath(full, work_dir),
                    "type": "dir" if os.path.isdir(full) else "file",
                    "size": stat.st_size,
                    "modified": stat.st_mtime,
                })
            return results
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    def _is_allowed(self, path: str) -> bool:
        """检查路径是否在沙箱目录范围内"""
        real_path = os.path.realpath(path)
        base_real = os.path.realpath(self._base_dir)
        return real_path.startswith(base_real + "/") or real_path == base_real
