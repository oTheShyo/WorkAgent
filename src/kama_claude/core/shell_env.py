from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass


# 探测到的 shell 信息：bash 表示类 Unix shell（含 Git Bash / WSL），cmd 表示 Windows cmd.exe
# spawn_args 为传给 asyncio.create_subprocess_exec 的参数前缀；
# 为 None 时退回 asyncio.create_subprocess_shell（Windows 上即 cmd.exe）
@dataclass(frozen=True)
class ShellInfo:
    os_name: str
    shell: str  # "bash" | "cmd"
    spawn_args: tuple[str, ...] | None
    prompt_hint: str


# Windows 上常见的 Git Bash 安装路径（shutil.which 找不到时回退探测）
_WINDOWS_BASH_CANDIDATES = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    r"C:\Git\bin\bash.exe",
)

# 退回 cmd.exe 时注入给模型的系统提示，避免其生成 Unix 命令
_CMD_HINT = (
    "You are operating on Microsoft Windows. The available shell is `cmd.exe` "
    "(Windows Command Prompt), NOT a Unix shell.\n"
    "- Use Windows commands: `dir`, `type`, `cd`, `copy`, `move`, `del`, `mkdir`, "
    "`rmdir`, `findstr`, `where`, `set`, `echo`, `for`, `powershell -Command \"...\"`.\n"
    "- Do NOT use Unix commands: `ls`, `cat`, `grep`, `rm`, `cp`, `mv`, `pwd`, "
    "`find`, `curl`, `sed`, `awk`.\n"
    "- Command chaining with `&&` and `|` works. Use `&&` to run steps sequentially.\n"
    "- For anything complex, prefer `powershell -Command \"...\"` which supports "
    "most Unix-like operations.\n"
    "- File paths may use backslashes or forward slashes; prefer forward slashes "
    "to avoid escaping.\n"
    "- Avoid interactive commands (they will time out)."
)


# 探测当前运行环境的 shell：Windows 优先找 bash（Git Bash / WSL），找不到退回 cmd
def _detect() -> ShellInfo:
    os_name = platform.system() or "Unknown"
    if os_name != "Windows":
        # 非 Windows 默认使用 bash；找不到则退回系统 shell（/bin/sh）
        bash = shutil.which("bash")
        if bash:
            return ShellInfo(os_name, "bash", (bash, "-c"), "")
        return ShellInfo(os_name, "sh", None, "")

    # Windows：先尝试 PATH 中的 bash
    bash = shutil.which("bash")
    if bash:
        return ShellInfo("Windows", "bash", (bash, "-c"), "")

    # 再尝试常见 Git Bash 安装路径
    for cand in _WINDOWS_BASH_CANDIDATES:
        if os.path.exists(cand):
            return ShellInfo("Windows", "bash", (cand, "-c"), "")

    # 再尝试 WSL
    wsl = shutil.which("wsl")
    if wsl:
        return ShellInfo("Windows", "bash", (wsl, "bash", "-c"), "")

    # 都没有：退回 cmd.exe，并注入 Windows 提示
    return ShellInfo("Windows", "cmd", None, _CMD_HINT)


_INFO: ShellInfo | None = None


# 返回缓存的 shell 信息（首次调用时探测）
def shell_info() -> ShellInfo:
    global _INFO
    if _INFO is None:
        _INFO = _detect()
    return _INFO


# 仅供测试：重置缓存，强制下次重新探测
def _reset_cache() -> None:
    global _INFO
    _INFO = None
