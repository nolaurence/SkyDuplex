"""Windows 应用别名映射、开始菜单快捷方式检索与应用/URL 启动模块。

本模块负责：
- 维护中英文常用桌面应用别名映射表（`WINDOWS_APP_ALIASES`）
- 检索当前用户/公共开始菜单与桌面上的 `.lnk` 快捷方式
- 执行 `open_app`（URI scheme、`PATH` 可执行文件、`.lnk` 快捷方式、`cmd /c start` 兜底）与 `open_url`
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import webbrowser
from pathlib import Path

from .windows_win32 import _resolve_hook

WINDOWS_APP_ALIASES: dict[str, str] = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "谷歌浏览器": "chrome",
    "浏览器": "msedge",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "notepad": "notepad.exe",
    "记事本": "notepad.exe",
    "备忘录": "notepad.exe",
    "notes": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "计算器": "calc.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "画图": "mspaint.exe",
    "画板": "mspaint.exe",
    "白板": "mspaint.exe",
    "freeform": "mspaint.exe",
    "explorer": "explorer.exe",
    "finder": "explorer.exe",
    "访达": "explorer.exe",
    "文件资源管理器": "explorer.exe",
    "文件管理器": "explorer.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "终端": "wt.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "code": "code",
    "task manager": "taskmgr.exe",
    "任务管理器": "taskmgr.exe",
    "settings": "ms-settings:",
    "system settings": "ms-settings:",
    "系统设置": "ms-settings:",
    "设置": "ms-settings:",
    "control panel": "control.exe",
    "控制面板": "control.exe",
    "wechat": "WeChat",
    "微信": "WeChat",
    "qq": "QQ",
    "feishu": "Feishu",
    "lark": "Feishu",
    "飞书": "Feishu",
    "dingtalk": "DingTalk",
    "钉钉": "DingTalk",
    "网易云音乐": "cloudmusic",
    "netease music": "cloudmusic",
}


def _find_windows_shortcut(name: str) -> str | None:
    """在开始菜单（用户/公共）与桌面目录检索匹配的 `.lnk` 快捷方式。"""
    target_low = name.strip().lower()
    if not target_low:
        return None
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
    ]
    best_partial: str | None = None
    for root in roots:
        if not str(root) or not root.is_dir():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                stem = lnk.stem.lower()
                if stem == target_low:
                    return str(lnk)
                if best_partial is None and target_low in stem:
                    best_partial = str(lnk)
        except OSError:
            continue
    return best_partial


_ORIG_FIND_WINDOWS_SHORTCUT = _find_windows_shortcut


async def open_windows_app(raw_name: str, *, app_open_wait_ms: int = 200) -> None:
    """按别名、URI scheme、`PATH` 可执行文件、`.lnk` 快捷方式或 `cmd /c start` 启动 Windows 应用。"""
    cleaned = raw_name.strip().strip('"').strip("'")
    if not cleaned:
        return
    mapped = WINDOWS_APP_ALIASES.get(cleaned.lower(), WINDOWS_APP_ALIASES.get(cleaned, cleaned))
    # 直接 URI 协议（如 `ms-settings:`）
    if mapped.endswith(":") or "://" in mapped:
        os.startfile(mapped)  # type: ignore[attr-defined]
        if app_open_wait_ms > 0:
            await asyncio.sleep(app_open_wait_ms / 1000.0)
        return

    target: str | None = shutil.which(mapped)
    if not target and not mapped.lower().endswith(".exe"):
        target = shutil.which(mapped + ".exe")
    if not target:
        find_fn = _resolve_hook("_find_windows_shortcut", _find_windows_shortcut, _ORIG_FIND_WINDOWS_SHORTCUT)
        target = find_fn(mapped) or find_fn(cleaned)

    if target:
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        proc = await asyncio.create_subprocess_exec(
            "cmd.exe",
            "/c",
            "start",
            "",
            mapped,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        rc = await proc.wait()
        if rc != 0:
            raise RuntimeError(f"Failed to open Windows application {raw_name!r}")
    if app_open_wait_ms > 0:
        await asyncio.sleep(app_open_wait_ms / 1000.0)


async def open_windows_url(raw_url: str, *, app_open_wait_ms: int = 200) -> None:
    """在默认浏览器中打开指定 URL（缺少协议前缀时自动补全 `https://`）。"""
    url = raw_url.strip()
    if not url:
        return
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url
    if hasattr(os, "startfile"):
        os.startfile(url)  # type: ignore[attr-defined]
    else:
        webbrowser.open(url)
    if app_open_wait_ms > 0:
        await asyncio.sleep(app_open_wait_ms / 1000.0)
