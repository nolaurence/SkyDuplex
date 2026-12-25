"""System 1 sub-100ms atomic fast-path router (no VLM round-trip needed)."""
from __future__ import annotations

import json
import re
import sys

from ..types import ActionCommand, ScreenFrame

_SCROLL_DOWN_RE = re.compile(
    r"^(?:请?(?:帮我)?(?:往|向)?下(?:滚|滚动|滑|滑动|翻)(?:一下|一点|一屏|一页)?|下一页|往下看|下翻|"
    r"scroll\s+down|page\s+down)$",
    re.IGNORECASE,
)
_SCROLL_UP_RE = re.compile(
    r"^(?:请?(?:帮我)?(?:往|向)?上(?:滚|滚动|滑|滑动|翻)(?:一下|一点|一屏|一页)?|上一页|往上看|上翻|"
    r"scroll\s+up|page\s+up)$",
    re.IGNORECASE,
)
_SCROLL_LEFT_RE = re.compile(
    r"^(?:请?(?:帮我)?(?:往|向)?左(?:滚|滚动|滑|滑动)(?:一下|一点)?|scroll\s+left)$",
    re.IGNORECASE,
)
_SCROLL_RIGHT_RE = re.compile(
    r"^(?:请?(?:帮我)?(?:往|向)?右(?:滚|滚动|滑|滑动)(?:一下|一点)?|scroll\s+right)$",
    re.IGNORECASE,
)
_ENTER_RE = re.compile(r"^(?:按?回车|回车一下|press\s+enter|enter)$", re.IGNORECASE)
_UNDO_RE = re.compile(r"^(?:撤回|撤销|撤销一下|undo|(?:ctrl|cmd)\+z)$", re.IGNORECASE)
_REDO_RE = re.compile(r"^(?:重做|恢复撤销|redo|(?:ctrl|cmd)\+y|cmd\+shift\+z)$", re.IGNORECASE)
_COPY_RE = re.compile(r"^(?:复制|拷贝|copy|(?:ctrl|cmd)\+c)$", re.IGNORECASE)
_PASTE_RE = re.compile(r"^(?:粘贴|paste|(?:ctrl|cmd)\+v)$", re.IGNORECASE)
_SELECT_ALL_RE = re.compile(r"^(?:全选|select\s+all|(?:ctrl|cmd)\+a)$", re.IGNORECASE)
_SAVE_RE = re.compile(r"^(?:保存|保存一下|save|(?:ctrl|cmd)\+s)$", re.IGNORECASE)
_PAUSE_PLAY_RE = re.compile(
    r"^(?:暂停|暂停播放|继续播放|播放|暂停一下|pause|play|play\s*pause)$",
    re.IGNORECASE,
)
_MUTE_RE = re.compile(r"^(?:静音|取消静音|mute|unmute)$", re.IGNORECASE)
_VOL_UP_RE = re.compile(r"^(?:调大音量|音量大一点|大声一点|volume\s+up)$", re.IGNORECASE)
_VOL_DOWN_RE = re.compile(r"^(?:调小音量|音量小一点|小声一点|volume\s+down)$", re.IGNORECASE)
_SWITCH_WINDOW_RE = re.compile(
    r"^(?:切窗口|切换窗口|切一下窗口|上一个窗口|换个窗口|switch\s+window|(?:alt|cmd)\+tab)$",
    re.IGNORECASE,
)
_REFRESH_RE = re.compile(r"^(?:刷新|刷新页面|refresh|reload|f5|(?:ctrl|cmd)\+r)$", re.IGNORECASE)
_BACK_RE = re.compile(r"^(?:后退|返回上一页|返回|go\s+back)$", re.IGNORECASE)
_ESC_RE = re.compile(r"^(?:按?\s*esc|退出全屏|escape)$", re.IGNORECASE)
_OPEN_APP_RE = re.compile(
    r"^(?:请?(?:帮我|给我|帮我把|把)?)?(?:打开|启动|开启)(?:一下)?\s*(.+?)(?:吧|呗|好吗|可以吗|谢谢|了)?$",
    re.IGNORECASE,
)
_DIRECT_TYPE_RE = re.compile(
    r"^(?:请?(?:帮我|给我)?(?:再|直接|在里面|在这里|往里|往里面)?)?"
    r"(?:输入|键入|录入|打字|写入|填入|填一下|写一下|写个|打个|输个|输一下|type)"
    r"(?:一下|内容|文本|文字)?\s*[:：]?\s*(.+)$",
    re.IGNORECASE,
)
_DIRECT_TYPE_TRAILING_ENTER_RE = re.compile(
    r"^(.*?)(?:(?:并|然后|再|并且)?(?:按一下|按)?回车)\s*$",
    re.IGNORECASE,
)
_DIRECT_TYPE_DISQUALIFY_RE = re.compile(
    r"(?:然后(?:点|点击|搜索|搜一下|打开|关闭|切换)|再去|接着(?:点|打开|搜))",
    re.IGNORECASE,
)
_EXPLICIT_QUOTES: tuple[tuple[str, str], ...] = (
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("「", "」"),
    ("『", "』"),
)


def extract_direct_type_spec(text: str) -> tuple[str, bool] | None:
    """Extract `(payload, press_enter)` for unambiguous direct dictation commands into the focused input.

    Returns `None` for compound commands that also specify a UI target (e.g. "在搜索框输入天气",
    "点击输入框并输入你好", "打开记事本输入你好") so those go to System 2 VLM grounding.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    m = _DIRECT_TYPE_RE.fullmatch(raw)
    if not m:
        return None
    body = m.group(1).strip()
    if not body or _DIRECT_TYPE_DISQUALIFY_RE.search(body):
        return None

    press_enter = False
    m_ent = _DIRECT_TYPE_TRAILING_ENTER_RE.fullmatch(body)
    if m_ent and m_ent.group(1).strip():
        body = m_ent.group(1).strip().rstrip("，,、 ")
        press_enter = True

    quoted = False
    for left_q, right_q in _EXPLICIT_QUOTES:
        if len(body) >= 2 and body.startswith(left_q) and body.endswith(right_q):
            body = body[len(left_q) : -len(right_q)]
            quoted = True
            break

    if not quoted:
        # Strip trailing ASR auto-punctuation (e.g. SenseVoice appends "。" to "输入你好。")
        body = re.sub(r"[。，！？]+$", "", body).strip()

    if not body:
        return None
    return body, press_enter


def match_direct_type_commands(text: str) -> list[ActionCommand] | None:
    """Match pure direct typing commands (e.g. `输入你好世界`, `帮我输入 hello`, `type foo`)."""
    spec = extract_direct_type_spec(text)
    if spec is None:
        return None
    payload, press_enter = spec
    cmds = [
        ActionCommand(
            verb="type",
            args={"text": payload},
            raw=f"type {json.dumps(payload, ensure_ascii=False)}",
        )
    ]
    if press_enter:
        cmds.append(ActionCommand(verb="press", args={"keys": ["enter"]}, raw="press enter"))
    return cmds


def is_follow_up_input_intent(text: str) -> bool:
    """Return True when `text` is a follow-up typing/editing intent that should chain after an in-flight click."""
    if match_direct_type_commands(text) is not None:
        return True
    cleaned = re.sub(r"[。，！？,.!?~～]+$", "", (text or "").strip()).strip()
    return bool(
        cleaned
        and (
            _ENTER_RE.fullmatch(cleaned)
            or _PASTE_RE.fullmatch(cleaned)
            or _SELECT_ALL_RE.fullmatch(cleaned)
        )
    )

# Direct Windows / Linux app aliases for sub-100ms System 1 launch (single-step open only)
_FAST_OPEN_APPS_WIN: dict[str, str] = {
    "chrome": "chrome",
    "chrome浏览器": "chrome",
    "chrome 浏览器": "chrome",
    "谷歌": "chrome",
    "谷歌浏览器": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "微软浏览器": "msedge",
    "记事本": "notepad",
    "notepad": "notepad",
    "计算器": "calc",
    "calculator": "calc",
    "设置": "ms-settings:",
    "系统设置": "ms-settings:",
    "控制面板": "control",
    "任务管理器": "taskmgr",
    "资源管理器": "explorer",
    "文件资源管理器": "explorer",
    "我的电脑": "explorer",
    "终端": "wt",
    "命令行": "cmd",
    "powershell": "pwsh",
    "画图": "mspaint",
    "微信": "WeChat",
    "wechat": "WeChat",
    "qq": "QQ",
    "vscode": "code",
    "vs code": "code",
    "浏览器": "chrome",
}

# Native macOS app bundle names for `open -a`
_FAST_OPEN_APPS_MACOS: dict[str, str] = {
    "chrome": "Google Chrome",
    "chrome浏览器": "Google Chrome",
    "chrome 浏览器": "Google Chrome",
    "谷歌": "Google Chrome",
    "谷歌浏览器": "Google Chrome",
    "google chrome": "Google Chrome",
    "浏览器": "Google Chrome",
    "safari": "Safari",
    "safari浏览器": "Safari",
    "safari 浏览器": "Safari",
    "edge": "Microsoft Edge",
    "微软浏览器": "Microsoft Edge",
    "备忘录": "Notes",
    "记事本": "Notes",
    "notes": "Notes",
    "计算器": "Calculator",
    "calculator": "Calculator",
    "设置": "System Settings",
    "系统设置": "System Settings",
    "访达": "Finder",
    "finder": "Finder",
    "文件管理器": "Finder",
    "终端": "Terminal",
    "terminal": "Terminal",
    "命令行": "Terminal",
    "微信": "WeChat",
    "wechat": "WeChat",
    "qq": "QQ",
    "飞书": "Lark",
    "feishu": "Lark",
    "lark": "Lark",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "音乐": "Music",
    "日历": "Calendar",
    "邮件": "Mail",
}

# Backward-compatible alias exported for tests/callers
_FAST_OPEN_APPS = _FAST_OPEN_APPS_WIN


def match_fast_path_commands(
    text: str,
    *,
    frame: ScreenFrame | None = None,
    platform: str | None = None,
) -> list[ActionCommand] | None:
    """Match unambiguous atomic desktop commands for System 1 instant execution.

    Returns a list of `ActionCommand`s if matched, or `None` to escalate to System 2 VLM.
    """
    cleaned = re.sub(r"[。，！？,.!?~～]+$", "", (text or "").strip()).strip()
    if not cleaned:
        return None

    is_mac = (platform or sys.platform) == "darwin"
    mod = "cmd" if is_mac else "ctrl"

    cx = (frame.width // 2) if (frame and frame.width > 0) else 640
    cy = (frame.height // 2) if (frame and frame.height > 0) else 360

    if _SCROLL_DOWN_RE.fullmatch(cleaned):
        return [ActionCommand(verb="scroll", args={"x": cx, "y": cy, "dx": 0, "dy": 420}, raw=f"scroll {cx} {cy} 0 420")]
    if _SCROLL_UP_RE.fullmatch(cleaned):
        return [ActionCommand(verb="scroll", args={"x": cx, "y": cy, "dx": 0, "dy": -420}, raw=f"scroll {cx} {cy} 0 -420")]
    if _SCROLL_LEFT_RE.fullmatch(cleaned):
        return [ActionCommand(verb="scroll", args={"x": cx, "y": cy, "dx": -360, "dy": 0}, raw=f"scroll {cx} {cy} -360 0")]
    if _SCROLL_RIGHT_RE.fullmatch(cleaned):
        return [ActionCommand(verb="scroll", args={"x": cx, "y": cy, "dx": 360, "dy": 0}, raw=f"scroll {cx} {cy} 360 0")]
    if _ENTER_RE.fullmatch(cleaned):
        return [ActionCommand(verb="press", args={"keys": ["enter"]}, raw="press enter")]
    if _UNDO_RE.fullmatch(cleaned):
        return [ActionCommand(verb="hotkey", args={"keys": [mod, "z"]}, raw=f"hotkey {mod}+z")]
    if _REDO_RE.fullmatch(cleaned):
        if is_mac:
            return [ActionCommand(verb="hotkey", args={"keys": ["cmd", "shift", "z"]}, raw="hotkey cmd+shift+z")]
        return [ActionCommand(verb="hotkey", args={"keys": ["ctrl", "y"]}, raw="hotkey ctrl+y")]
    if _COPY_RE.fullmatch(cleaned):
        return [ActionCommand(verb="hotkey", args={"keys": [mod, "c"]}, raw=f"hotkey {mod}+c")]
    if _PASTE_RE.fullmatch(cleaned):
        return [ActionCommand(verb="hotkey", args={"keys": [mod, "v"]}, raw=f"hotkey {mod}+v")]
    if _SELECT_ALL_RE.fullmatch(cleaned):
        return [ActionCommand(verb="hotkey", args={"keys": [mod, "a"]}, raw=f"hotkey {mod}+a")]
    if _SAVE_RE.fullmatch(cleaned):
        return [ActionCommand(verb="hotkey", args={"keys": [mod, "s"]}, raw=f"hotkey {mod}+s")]
    if _PAUSE_PLAY_RE.fullmatch(cleaned):
        return [ActionCommand(verb="press", args={"keys": ["play_pause"]}, raw="press play_pause")]
    if _MUTE_RE.fullmatch(cleaned):
        return [ActionCommand(verb="press", args={"keys": ["volume_mute"]}, raw="press volume_mute")]
    if _VOL_UP_RE.fullmatch(cleaned):
        return [ActionCommand(verb="press", args={"keys": ["volume_up"]}, raw="press volume_up")]
    if _VOL_DOWN_RE.fullmatch(cleaned):
        return [ActionCommand(verb="press", args={"keys": ["volume_down"]}, raw="press volume_down")]
    if _SWITCH_WINDOW_RE.fullmatch(cleaned):
        if is_mac:
            return [ActionCommand(verb="hotkey", args={"keys": ["cmd", "tab"]}, raw="hotkey cmd+tab")]
        return [ActionCommand(verb="hotkey", args={"keys": ["alt", "tab"]}, raw="hotkey alt+tab")]
    if _REFRESH_RE.fullmatch(cleaned):
        return [ActionCommand(verb="hotkey", args={"keys": [mod, "r"]}, raw=f"hotkey {mod}+r")]
    if _BACK_RE.fullmatch(cleaned):
        if is_mac:
            return [ActionCommand(verb="hotkey", args={"keys": ["cmd", "["]}, raw="hotkey cmd+[")]
        return [ActionCommand(verb="hotkey", args={"keys": ["alt", "left"]}, raw="hotkey alt+left")]
    if _ESC_RE.fullmatch(cleaned):
        return [ActionCommand(verb="press", args={"keys": ["esc"]}, raw="press esc")]

    # Single-step app launch (e.g. "帮我打开 Chrome" / "打开谷歌浏览器" / "打开记事本").
    # Multi-step goals like "帮我打开浏览器搜索今天的天气" are NOT matched here and go to System 2 VLM.
    if m_open := _OPEN_APP_RE.fullmatch(cleaned):
        target_raw = m_open.group(1).strip()
        target_low = target_raw.lower()
        app_map = _FAST_OPEN_APPS_MACOS if is_mac else _FAST_OPEN_APPS_WIN
        if target_low in app_map:
            app_name = app_map[target_low]
            return [ActionCommand(verb="open_app", args={"text": app_name}, raw=f'open_app "{app_name}"')]
    return None
