from __future__ import annotations

from unittest.mock import patch

from kama_claude.core import shell_env
from kama_claude.core.context import ExecutionContext


# 功能：非 Windows 且 PATH 中有 bash 时返回 bash shell 并使用 -c 前缀
# 设计：mock platform.system 返回 Linux，shutil.which("bash") 返回路径，断言 spawn_args
def test_unix_with_bash() -> None:
    shell_env._reset_cache()
    with patch.object(shell_env.platform, "system", return_value="Linux"), patch.object(
        shell_env.shutil, "which", return_value="/usr/bin/bash"
    ):
        info = shell_env.shell_info()
    assert info.os_name == "Linux"
    assert info.shell == "bash"
    assert info.spawn_args == ("/usr/bin/bash", "-c")
    assert info.prompt_hint == ""


# 功能：Windows 且找到 Git Bash 时使用其绝对路径作为 bash
# 设计：mock platform 为 Windows，which 返回 None，os.path.exists 对 Git 路径返回 True
def test_windows_git_bash() -> None:
    shell_env._reset_cache()
    git = r"C:\Program Files\Git\bin\bash.exe"
    with patch.object(shell_env.platform, "system", return_value="Windows"), patch.object(
        shell_env.shutil, "which", return_value=None
    ), patch.object(shell_env.os.path, "exists", side_effect=lambda p: p == git):
        info = shell_env.shell_info()
    assert info.os_name == "Windows"
    assert info.shell == "bash"
    assert info.spawn_args == (git, "-c")
    assert info.prompt_hint == ""


# 功能：Windows 找到 wsl 时使用 wsl bash -c 前缀
# 设计：mock platform 为 Windows，which("bash") 返回 None，which("wsl") 返回路径
def test_windows_wsl() -> None:
    shell_env._reset_cache()
    with patch.object(shell_env.platform, "system", return_value="Windows"), patch.object(
        shell_env.shutil, "which", side_effect=lambda x: "wsl" if x == "wsl" else None
    ), patch.object(shell_env.os.path, "exists", return_value=False):
        info = shell_env.shell_info()
    assert info.shell == "bash"
    assert info.spawn_args == ("wsl", "bash", "-c")
    assert info.prompt_hint == ""


# 功能：Windows 完全找不到 bash/wsl 时退回 cmd 并生成 Windows 提示
# 设计：mock platform 为 Windows，which 全部返回 None，exists 返回 False
def test_windows_fallback_cmd() -> None:
    shell_env._reset_cache()
    with patch.object(shell_env.platform, "system", return_value="Windows"), patch.object(
        shell_env.shutil, "which", return_value=None
    ), patch.object(shell_env.os.path, "exists", return_value=False):
        info = shell_env.shell_info()
    assert info.os_name == "Windows"
    assert info.shell == "cmd"
    assert info.spawn_args is None
    assert "cmd.exe" in info.prompt_hint
    assert "Do NOT use Unix commands" in info.prompt_hint


# 功能：shell_info 结果被缓存，第二次调用不重新探测
# 设计：连续两次调用返回同一对象（id 相同）
def test_shell_info_cached() -> None:
    shell_env._reset_cache()
    a = shell_env.shell_info()
    b = shell_env.shell_info()
    assert a is b


# 功能：cmd 回退时系统提示词包含 Shell Environment section 与 Windows 提示
# 设计：强制 context 使用的 shell_info 返回 cmd 类型，构造 context 并断言 hint 被注入
def test_context_injects_cmd_hint() -> None:
    shell_env._reset_cache()
    cmd_info = shell_env.ShellInfo("Windows", "cmd", None, "USE WINDOWS CMD HERE")
    with patch("kama_claude.core.context.shell_info", return_value=cmd_info):
        ctx = ExecutionContext(run_id="r1", goal="g", max_steps=1)
        prompt = ctx.system_prompt("BASE")
    assert "BASE" in prompt
    assert "## Shell Environment" in prompt
    assert "USE WINDOWS CMD HERE" in prompt


# 功能：bash 类型（无提示）时系统提示词不含 Shell Environment section
# 设计：强制 context 使用的 shell_info 返回 bash 类型（空 prompt_hint），断言不注入 hint
def test_context_no_hint_for_bash() -> None:
    shell_env._reset_cache()
    bash_info = shell_env.ShellInfo("Linux", "bash", ("bash", "-c"), "")
    with patch("kama_claude.core.context.shell_info", return_value=bash_info):
        ctx = ExecutionContext(run_id="r1", goal="g", max_steps=1)
        prompt = ctx.system_prompt("BASE")
    assert prompt == "BASE"
