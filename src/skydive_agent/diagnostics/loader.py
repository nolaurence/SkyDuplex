"""SkyDuplex `runs/` 会话日志加载器、容错解析器、时间轴关联器与坐标映射引擎。"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from ..actions.parser import parse_action_line
from .models import (
    POINTER_ACTION_VERBS,
    ActionItem,
    ActionOverlay,
    FrameRef,
    LoadedRun,
    TimelineStep,
    UserTurn,
)

# `history.txt` 解析正则，完全匹配 `HistoryStore` 写入格式
_HISTORY_LINE_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\]\s*(.*)$")
_SESSION_BANNER_RE = re.compile(
    r"^===\s*SKYDIVE-AGENT SESSION\s+(\S+)\s+(STARTED|RESUMED)\s+AT\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\s*===$"
)
_USER_TAG_RE = re.compile(r"^\[USER:([^\]]+)\]\s*(.*)$")
_SCREENSHOT_TAG_RE = re.compile(
    r"^\[SCREENSHOT:([^\]]+)\]\s+seq=(\d+)\s+size=(\d+)x(\d+)\s+file=(\S+)"
)
_FAST_ACTION_TAG_RE = re.compile(
    r"^\[FAST_ACTION\s+step=(\d+)(?:\s+ttft=([0-9.]+)ms)?\]"
)
_ACTION_SUBLINE_RE = re.compile(
    r"^\s*-\s+\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\]\s+(.+?)\s+->\s+(OK|ERR\(.+\))\s+\(([0-9.]+)ms\)(?:\s+\[dry-run\])?\s*$"
)
_REFLECT_TAG_RE = re.compile(
    r"^\[LOW_THINK_REFLECT\s+step=(\d+)\s+([0-9.]+)ms(?:\s+reasoning_tokens=(\d+))?\]\s*(.*)$"
)
_BASH_TAG_RE = re.compile(
    r"^\[SLOW_BASH\s+(BLOCKED|exit=(-?\d+))\s+([0-9.]+)ms\]\s+\$\s*(.*)$"
)
_EVICTION_TAG_RE = re.compile(
    r"^\[CONTEXT_32K_SLIDE\]\s+evicted=(\d+)\s+kept=(\d+)\s+est_tokens=(\d+)"
)
_RECALL_TAG_RE = re.compile(
    r"^\[HISTORY_RECALL\]\s+range=(.+?)\s+lines=(\d+)\s+frames=(\d+)/(\d+)"
)
_REF_IN_RAW_RE = re.compile(r"(?:^|[\s(\[])@(?:s[0-9a-zA-Z]+:)?(e\d+)\b", re.IGNORECASE)
_STALE_REF_ERR_RE = re.compile(
    r"stale_ref|not in the current ui snapshot",
    re.IGNORECASE,
)


def parse_ts_to_epoch(ts_str: str) -> float:
    """将 `YYYY-MM-DD HH:MM:SS(.fff)` 字符串转为本地 Unix 时间戳，失败时返回 0.0。"""
    s = (ts_str or "").strip().replace("T", " ")
    if not s:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            continue
    return 0.0


def is_run_dir(path: Path) -> bool:
    """判断路径是否为单个 SkyDuplex 会话目录（含 events.jsonl / history.txt / frames 目录）。"""
    try:
        if not path.is_dir():
            return False
        return (
            (path / "events.jsonl").is_file()
            or (path / "history.txt").is_file()
            or (path / "frames").is_dir()
        )
    except OSError:
        return False


def discover_run_dirs(target: str | Path) -> tuple[bool, list[Path]]:
    """探测目标路径是单会话目录还是多会话根目录。

    返回 `(is_batch, run_dirs)`：
    - 若 `target` 自身是会话目录，返回 `(False, [target])`；
    - 否则扫描其一级子目录中所有合法会话目录并按目录名排序返回 `(True, [...])`。
    """
    root = Path(target).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"未找到目标路径：{root}")
    if root.is_file():
        # 允许用户直接指向 events.jsonl 或 history.txt
        if root.name in ("events.jsonl", "history.txt") and is_run_dir(root.parent):
            return False, [root.parent]
        raise ValueError(f"目标路径不是会话目录或支持的日志文件：{root}")

    if is_run_dir(root):
        return False, [root]

    found: list[Path] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if is_run_dir(child):
            found.append(child)
    return True, found


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (ValueError, TypeError):
        return None


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(round(float(val)))
    except (ValueError, TypeError):
        return None


def _probe_image_size(path: Path) -> tuple[int, int]:
    """当日志未记录帧宽高时，使用 Pillow 读取图片实际尺寸。"""
    if not path.is_file():
        return 0, 0
    try:
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return 0, 0


def _extract_refs(args: dict[str, Any], raw: str) -> list[str]:
    """提取动作中使用的所有 `@eN` 引用列表（规范化为 `eN`）。"""
    refs: list[str] = []
    for key in ("ref", "ref1", "ref2"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            norm = val.strip().lstrip("@").lower()
            if norm.startswith("s") and ":" in norm:
                norm = norm.split(":", 1)[1]
            if norm and norm not in refs:
                refs.append(norm)
    if raw:
        for m in _REF_IN_RAW_RE.finditer(raw):
            norm = m.group(1).lower()
            if norm not in refs:
                refs.append(norm)
    return refs


def _normalize_coord_space_arg(coord_space: str | None) -> str:
    cs = (coord_space or "auto").strip().lower()
    if cs in ("normalized", "norm", "1000"):
        return "1000"
    if cs in ("pixel", "px"):
        return "pixel"
    return "auto"


def _parse_history_reflection_summaries(history_path: Path) -> list[tuple[str, int | None, str]]:
    """从 `history.txt` 提取 `[LOW_THINK_REFLECT]` 紧随的 `low_think_summary`，用于丰富 `events.jsonl` 回放详情。"""
    if not history_path.is_file():
        return []
    out: list[tuple[str, int | None, str]] = []
    try:
        lines = history_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    pending_ts: str | None = None
    pending_step: int | None = None
    for ln in lines:
        m_ts = _HISTORY_LINE_TS_RE.match(ln)
        if m_ts:
            ts_str, body = m_ts.group(1), m_ts.group(2)
            m_ref = _REFLECT_TAG_RE.match(body)
            if m_ref:
                pending_ts = ts_str
                pending_step = int(m_ref.group(1))
            else:
                pending_ts = None
                pending_step = None
            continue
        if pending_ts is not None and ln.lstrip().startswith("- low_think_summary:"):
            summary = ln.split("low_think_summary:", 1)[1].strip()
            if summary:
                out.append((pending_ts, pending_step, summary))
            pending_ts = None
            pending_step = None
    return out


def _parse_events_jsonl(events_path: Path) -> tuple[list[dict[str, Any]], int, list[str]]:
    """容错解析 `events.jsonl`，跳过损坏 JSON 行并记录告警。"""
    records: list[dict[str, Any]] = []
    corrupt_count = 0
    warnings: list[str] = []
    try:
        raw_lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return [], 0, [f"无法读取 events.jsonl：{exc}"]

    for line_no, raw in enumerate(raw_lines, start=1):
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as exc:
            corrupt_count += 1
            if len(warnings) < 20:
                warnings.append(f"events.jsonl 第 {line_no} 行 JSON 损坏已跳过：{exc.msg}")
            continue
        if not isinstance(obj, dict):
            corrupt_count += 1
            if len(warnings) < 20:
                warnings.append(f"events.jsonl 第 {line_no} 行非 JSON 对象已跳过")
            continue
        records.append(obj)
    return records, corrupt_count, warnings


def _parse_history_txt_as_events(history_path: Path) -> tuple[list[dict[str, Any]], int, list[str], str]:
    """当 `events.jsonl` 缺失或为空时，自动回退解析 `history.txt` 为统一事件列表。"""
    records: list[dict[str, Any]] = []
    corrupt_count = 0
    warnings: list[str] = []
    banner_ts = ""
    try:
        lines = history_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return [], 0, [f"无法读取 history.txt：{exc}"], ""

    # 先按时间戳行分块
    blocks: list[tuple[str, str, list[str]]] = []
    cur_ts = ""
    cur_head = ""
    cur_subs: list[str] = []

    for ln in lines:
        if not ln.strip():
            continue
        m_ban = _SESSION_BANNER_RE.match(ln.strip())
        if m_ban:
            if not banner_ts:
                banner_ts = m_ban.group(3)
            continue
        m_ts = _HISTORY_LINE_TS_RE.match(ln)
        if m_ts:
            if cur_ts:
                blocks.append((cur_ts, cur_head, cur_subs))
            cur_ts = m_ts.group(1)
            cur_head = m_ts.group(2)
            cur_subs = []
        elif cur_ts and (ln.startswith("  ") or ln.startswith("\t")):
            cur_subs.append(ln)

    if cur_ts:
        blocks.append((cur_ts, cur_head, cur_subs))

    seq_idx = 0
    for ts_str, head, subs in blocks:
        seq_idx += 1
        ts_val = parse_ts_to_epoch(ts_str)
        base = {
            "idx": seq_idx,
            "event_id": f"hist_{seq_idx}",
            "ts": round(ts_val, 3),
            "ts_str": ts_str,
        }

        if m := _USER_TAG_RE.match(head):
            records.append(
                {
                    **base,
                    "kind": "user_input",
                    "source": m.group(1).strip(),
                    "text": m.group(2).strip(),
                }
            )
            continue

        if m := _SCREENSHOT_TAG_RE.match(head):
            records.append(
                {
                    **base,
                    "kind": "screenshot",
                    "label": m.group(1).strip(),
                    "seq": int(m.group(2)),
                    "width": int(m.group(3)),
                    "height": int(m.group(4)),
                    "file": m.group(5).strip(),
                }
            )
            continue

        if m := _FAST_ACTION_TAG_RE.match(head):
            step_num = int(m.group(1))
            ttft_ms = float(m.group(2)) if m.group(2) is not None else None
            results: list[dict[str, Any]] = []
            raw_parts: list[str] = []
            for sub in subs:
                m_act = _ACTION_SUBLINE_RE.match(sub)
                if m_act:
                    act_ts = m_act.group(1)
                    raw_cmd = m_act.group(2).strip()
                    status_tok = m_act.group(3)
                    elapsed_ms = float(m_act.group(4))
                    simulated = "[dry-run]" in sub
                    ok = status_tok == "OK"
                    err: str | None = None
                    if not ok and status_tok.startswith("ERR(") and status_tok.endswith(")"):
                        err = status_tok[4:-1]
                    parsed_cmd = parse_action_line(raw_cmd)
                    if parsed_cmd is not None:
                        verb = parsed_cmd.verb
                        args = dict(parsed_cmd.args)
                    else:
                        toks = raw_cmd.split(None, 1)
                        verb = toks[0].lower() if toks else "unknown"
                        args = {}
                    raw_parts.append(raw_cmd)
                    results.append(
                        {
                            "raw": raw_cmd,
                            "verb": verb,
                            "args": args,
                            "ok": ok,
                            "error": err,
                            "elapsed_ms": elapsed_ms,
                            "simulated": simulated,
                            "ts": act_ts,
                        }
                    )
                elif sub.lstrip().startswith("- raw:"):
                    raw_parts.append(sub.split("- raw:", 1)[1].strip())
            records.append(
                {
                    **base,
                    "kind": "fast_action",
                    "step": step_num,
                    "ttft_ms": ttft_ms,
                    "raw": "\n".join(raw_parts),
                    "results": results,
                }
            )
            continue

        if m := _REFLECT_TAG_RE.match(head):
            step_num = int(m.group(1))
            elapsed_ms = float(m.group(2))
            rtok = int(m.group(3)) if m.group(3) is not None else None
            payload_str = m.group(4).strip()
            decision: dict[str, Any] = {}
            if payload_str:
                try:
                    loaded = json.loads(payload_str)
                    if isinstance(loaded, dict):
                        decision = loaded
                except json.JSONDecodeError:
                    corrupt_count += 1
                    warnings.append(f"history.txt 反思决策 JSON 解析失败（时间 {ts_str}）")
            summary = ""
            for sub in subs:
                if sub.lstrip().startswith("- low_think_summary:"):
                    summary = sub.split("low_think_summary:", 1)[1].strip()
                    break
            ev: dict[str, Any] = {
                **base,
                "kind": "reflection",
                "step": step_num,
                "elapsed_ms": elapsed_ms,
                "decision": decision,
                "reasoning_summary": summary,
            }
            if rtok is not None:
                ev["reasoning_tokens"] = rtok
            records.append(ev)
            continue

        if m := _BASH_TAG_RE.match(head):
            blocked = m.group(1) == "BLOCKED"
            exit_code = -1 if blocked else int(m.group(2))
            elapsed_ms = float(m.group(3))
            cmd = m.group(4).strip()
            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            for sub in subs:
                stripped = sub.lstrip()
                if stripped.startswith("- stdout:"):
                    stdout_parts.append(stripped.split("- stdout:", 1)[1].strip())
                elif stripped.startswith("- stderr:"):
                    stderr_parts.append(stripped.split("- stderr:", 1)[1].strip())
            records.append(
                {
                    **base,
                    "kind": "bash",
                    "command": cmd,
                    "exit_code": exit_code,
                    "blocked": blocked,
                    "elapsed_ms": elapsed_ms,
                    "stdout": "\n".join(stdout_parts),
                    "stderr": "\n".join(stderr_parts),
                }
            )
            continue

        if m := _EVICTION_TAG_RE.match(head):
            records.append(
                {
                    **base,
                    "kind": "eviction",
                    "evicted": int(m.group(1)),
                    "kept": int(m.group(2)),
                    "est_tokens": int(m.group(3)),
                }
            )
            continue

        if m := _RECALL_TAG_RE.match(head):
            records.append(
                {
                    **base,
                    "kind": "recall",
                    "range": m.group(1).strip(),
                    "matched_lines": int(m.group(2)),
                    "attached_frames": int(m.group(3)),
                    "total_frames": int(m.group(4)),
                }
            )
            continue

        # 兼容自定义/扩展标签（如 [SUMMARY]、[WATCH]、[INTERRUPTED] 等）
        m_generic = re.match(r"^\[([A-Za-z0-9_:-]+)\]\s*(.*)$", head)
        if m_generic:
            tag = m_generic.group(1).lower()
            rest = m_generic.group(2).strip()
            if "summary" in tag:
                kind = "summary"
            elif "watch" in tag:
                kind = "watch"
            elif "interrupt" in tag:
                kind = "interrupted"
            else:
                kind = "other"
            records.append(
                {
                    **base,
                    "kind": kind,
                    "tag": m_generic.group(1),
                    "text": rest,
                    "details": "\n".join(s.strip() for s in subs),
                }
            )

    return records, corrupt_count, warnings, banner_ts


def _detect_coord_space(
    requested: str,
    raw_events: list[dict[str, Any]],
    frames_by_seq: dict[int, FrameRef],
    history_text_sample: str = "",
) -> tuple[str, str]:
    """自适应识别会话使用的坐标空间（`pixel` 截图像素坐标 vs `1000` 归一化坐标）。"""
    norm_req = _normalize_coord_space_arg(requested)
    if norm_req in ("pixel", "1000"):
        return norm_req, f"由参数显式指定为 {norm_req}"

    # 1. 显式字段线索
    explicit_votes: dict[str, int] = {"pixel": 0, "1000": 0}
    pixel_hard = 0
    norm_hard = 0
    ratio_votes: dict[str, int] = {"pixel": 0, "1000": 0}
    has_any_frame_size = False
    cur_w, cur_h = 0, 0
    if frames_by_seq:
        first_f = next(iter(frames_by_seq.values()))
        cur_w, cur_h = first_f.width, first_f.height
        if cur_w > 0 and cur_h > 0:
            has_any_frame_size = True

    for ev in raw_events:
        kind = str(ev.get("kind") or "").lower()
        if kind == "screenshot":
            w = _safe_int(ev.get("width")) or 0
            h = _safe_int(ev.get("height")) or 0
            if w > 0 and h > 0:
                cur_w, cur_h = w, h
                has_any_frame_size = True
            continue

        ev_cs = ev.get("coord_space")
        if isinstance(ev_cs, str) and ev_cs.strip():
            mapped = _normalize_coord_space_arg(ev_cs)
            if mapped in explicit_votes:
                explicit_votes[mapped] += 1

        if kind != "fast_action":
            continue

        for res in ev.get("results") or []:
            if not isinstance(res, dict):
                continue
            args = res.get("args")
            if not isinstance(args, dict):
                continue
            arg_cs = args.get("coord_space")
            if isinstance(arg_cs, str) and arg_cs.strip():
                mapped = _normalize_coord_space_arg(arg_cs)
                if mapped in explicit_votes:
                    explicit_votes[mapped] += 1

            # 收集该动作的所有 (x, y) 坐标对
            pairs: list[tuple[float, float, float | None, float | None]] = []
            for xk, yk, dxk, dyk in (
                ("x", "y", "display_x", "display_y"),
                ("x1", "y1", "display_x1", "display_y1"),
                ("x2", "y2", "display_x2", "display_y2"),
                ("cx", "cy", None, None),
            ):
                xv = _safe_float(args.get(xk))
                yv = _safe_float(args.get(yk))
                if xv is not None and yv is not None:
                    dxv = _safe_float(args.get(dxk)) if dxk else None
                    dyv = _safe_float(args.get(dyk)) if dyk else None
                    pairs.append((xv, yv, dxv, dyv))

            pts = args.get("points")
            if isinstance(pts, list):
                for pt in pts:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        xv, yv = _safe_float(pt[0]), _safe_float(pt[1])
                        if xv is not None and yv is not None:
                            pairs.append((xv, yv, None, None))

            for xv, yv, dxv, dyv in pairs:
                # 越界硬判定：若出现 >1005 的坐标且屏幕尺寸大于 1000，则必定是 pixel
                if (xv > 1005 and (cur_w == 0 or cur_w > 1000)) or (
                    yv > 1005 and (cur_h == 0 or cur_h > 1000)
                ):
                    pixel_hard += 1
                # 若 y 超过截图高度但仍在 0..1000 范围，或 x 超过截图宽度但仍在 0..1000，则必定是 0..1000 归一化坐标
                if cur_h > 0 and cur_h < 980 and yv > cur_h + 5 and yv <= 1005:
                    norm_hard += 1
                if cur_w > 0 and cur_w < 980 and xv > cur_w + 5 and xv <= 1005:
                    norm_hard += 1

                # 利用 display_x/display_y 与 (x, y) 在非正方形屏幕上的纵横比差异进行反推
                if (
                    dxv is not None
                    and dyv is not None
                    and dxv > 20
                    and dyv > 20
                    and xv > 20
                    and yv > 20
                    and cur_w > 0
                    and cur_h > 0
                ):
                    aspect = cur_w / float(cur_h)
                    if abs(aspect - 1.0) >= 0.15:
                        obs_ratio = (xv / yv) / (dxv / dyv)
                        # pixel 空间下 obs_ratio ≈ 1.0；1000 空间下 obs_ratio ≈ cur_h / cur_w
                        dist_pixel = abs(obs_ratio - 1.0)
                        dist_1000 = abs(obs_ratio - (1.0 / aspect))
                        if dist_pixel < dist_1000 * 0.6:
                            ratio_votes["pixel"] += 1
                        elif dist_1000 < dist_pixel * 0.6:
                            ratio_votes["1000"] += 1

    if explicit_votes["pixel"] > explicit_votes["1000"]:
        return "pixel", "根据事件/参数中的 coord_space=pixel 字段识别"
    if explicit_votes["1000"] > explicit_votes["pixel"]:
        return "1000", "根据事件/参数中的 coord_space=1000 字段识别"

    if norm_hard > 0 and pixel_hard == 0:
        return "1000", f"检测到 {norm_hard} 处坐标超出截屏像素边界且位于 0..1000 区间，判定为 0..1000 归一化坐标"
    if pixel_hard > 0 and norm_hard == 0:
        return "pixel", f"检测到 {pixel_hard} 处坐标超过 1000 像素上限，判定为原生像素坐标"
    if pixel_hard > 0 and norm_hard > 0:
        winner = "pixel" if pixel_hard >= norm_hard else "1000"
        return winner, f"混合坐标线索（pixel={pixel_hard}, 1000={norm_hard}），按多数采用 {winner}"

    if ratio_votes["pixel"] > ratio_votes["1000"]:
        return "pixel", "根据 display_x/display_y 与动作坐标纵横比推算为原生像素坐标"
    if ratio_votes["1000"] > ratio_votes["pixel"]:
        return "1000", "根据 display_x/display_y 与动作坐标纵横比推算为 0..1000 归一化坐标"

    # 文本线索（history.txt / reflection 文案）
    if history_text_sample:
        if re.search(r"coords\s*=\s*0\.\.1000|coord_space\s*=\s*['\"]?1000", history_text_sample, re.IGNORECASE):
            return "1000", "根据日志中的 0..1000 坐标空间线索识别"
        if re.search(r"coords\s*=\s*pixel|coord_space\s*=\s*['\"]?pixel", history_text_sample, re.IGNORECASE):
            return "pixel", "根据日志中的 pixel 坐标空间线索识别"

    if has_any_frame_size:
        return "pixel", "坐标均位于截屏尺寸内，按 SkyDuplex 默认原生像素坐标空间映射"
    return "1000", "未检测到截屏分辨率，默认按 0..1000 归一化坐标映射"


def _project_to_percent(
    x: float,
    y: float,
    *,
    coord_space: str,
    frame: FrameRef | None,
) -> tuple[float, float]:
    """将坐标 `(x, y)` 映射为画布百分比 `(0..100, 0..100)`。"""
    if coord_space == "pixel" and frame is not None and frame.width > 0 and frame.height > 0:
        xp = (x / float(frame.width)) * 100.0
        yp = (y / float(frame.height)) * 100.0
    else:
        xp = (x / 1000.0) * 100.0
        yp = (y / 1000.0) * 100.0
    return (
        round(max(0.0, min(100.0, xp)), 3),
        round(max(0.0, min(100.0, yp)), 3),
    )


def build_action_overlay(
    verb: str,
    args: dict[str, Any],
    *,
    ok: bool,
    error: str | None,
    coord_space: str,
    frame: FrameRef | None,
) -> ActionOverlay | None:
    """为包含空间坐标的动作构建画布标注对象（支持点、拖拽、折线、圆/椭圆）。"""
    v = (verb or "").lower()
    arg_cs = args.get("coord_space")
    eff_cs = _normalize_coord_space_arg(arg_cs) if isinstance(arg_cs, str) and arg_cs.strip() else coord_space
    if eff_cs == "auto":
        eff_cs = coord_space

    ref = str(args["ref"]).lstrip("@") if args.get("ref") else None
    ref2 = str(args["ref2"]).lstrip("@") if args.get("ref2") else None
    ref_label = str(args.get("ref_label") or "")

    # 1. 单点类动作：click / double_click / right_click / move / scroll / mouse_down / mouse_up / label
    if v in ("click", "double_click", "right_click", "move", "scroll", "mouse_down", "mouse_up", "label"):
        xv = _safe_float(args.get("x"))
        yv = _safe_float(args.get("y"))
        if xv is None or yv is None:
            return None
        xp, yp = _project_to_percent(xv, yv, coord_space=eff_cs, frame=frame)
        parts = [v]
        if ref:
            parts.append(f"@{ref}")
        if ref_label:
            parts.append(f'"{ref_label[:18]}"')
        parts.append(f"({int(round(xv))}, {int(round(yv))})")
        if v == "scroll":
            dx = _safe_int(args.get("dx")) or 0
            dy = _safe_int(args.get("dy")) or 0
            parts.append(f"d=({dx},{dy})")
        return ActionOverlay(
            kind="point",
            verb=v,
            label=" ".join(parts),
            coord_space=eff_cs,
            ok=ok,
            error=error,
            ref=ref,
            ref_label=ref_label,
            x_pct=xp,
            y_pct=yp,
            raw_x=xv,
            raw_y=yv,
            dx=_safe_int(args.get("dx")) if v == "scroll" else None,
            dy=_safe_int(args.get("dy")) if v == "scroll" else None,
            button=str(args.get("button") or ""),
        )

    # 2. 拖拽动作：drag x1 y1 x2 y2
    if v == "drag":
        x1 = _safe_float(args.get("x1"))
        y1 = _safe_float(args.get("y1"))
        x2 = _safe_float(args.get("x2"))
        y2 = _safe_float(args.get("y2"))
        if x1 is None or y1 is None or x2 is None or y2 is None:
            return None
        x1p, y1p = _project_to_percent(x1, y1, coord_space=eff_cs, frame=frame)
        x2p, y2p = _project_to_percent(x2, y2, coord_space=eff_cs, frame=frame)
        src_desc = f"@{ref}" if ref else f"({int(round(x1))},{int(round(y1))})"
        dst_desc = f"@{ref2}" if ref2 else f"({int(round(x2))},{int(round(y2))})"
        return ActionOverlay(
            kind="drag",
            verb=v,
            label=f"drag {src_desc} → {dst_desc}",
            coord_space=eff_cs,
            ok=ok,
            error=error,
            ref=ref,
            ref2=ref2,
            ref_label=ref_label,
            x_pct=x1p,
            y_pct=y1p,
            x2_pct=x2p,
            y2_pct=y2p,
            raw_x=x1,
            raw_y=y1,
            raw_x2=x2,
            raw_y2=y2,
        )

    # 3. 折线/画笔标注：stroke / pen / marker
    if v in ("stroke", "pen", "marker"):
        raw_pts = args.get("points")
        if not isinstance(raw_pts, list) or len(raw_pts) < 2:
            return None
        pts_pct: list[list[float]] = []
        for pt in raw_pts:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                px, py = _safe_float(pt[0]), _safe_float(pt[1])
                if px is not None and py is not None:
                    xp, yp = _project_to_percent(px, py, coord_space=eff_cs, frame=frame)
                    pts_pct.append([xp, yp])
        if len(pts_pct) < 2:
            return None
        return ActionOverlay(
            kind="polyline",
            verb=v,
            label=f"{v} ({len(pts_pct)} 点)",
            coord_space=eff_cs,
            ok=ok,
            error=error,
            x_pct=pts_pct[0][0],
            y_pct=pts_pct[0][1],
            x2_pct=pts_pct[-1][0],
            y2_pct=pts_pct[-1][1],
            points_pct=pts_pct,
        )

    # 4. 圆/椭圆标注：circle / ellipse
    if v in ("circle", "ellipse"):
        cx = _safe_float(args.get("cx"))
        cy = _safe_float(args.get("cy"))
        if cx is None or cy is None:
            return None
        cxp, cyp = _project_to_percent(cx, cy, coord_space=eff_cs, frame=frame)
        if v == "circle":
            r = _safe_float(args.get("r")) or 20.0
            rx_end, _ = _project_to_percent(cx + r, cy, coord_space=eff_cs, frame=frame)
            _, ry_end = _project_to_percent(cx, cy + r, coord_space=eff_cs, frame=frame)
            return ActionOverlay(
                kind="circle",
                verb=v,
                label=f"circle ({int(round(cx))}, {int(round(cy))}) r={int(round(r))}",
                coord_space=eff_cs,
                ok=ok,
                error=error,
                x_pct=cxp,
                y_pct=cyp,
                rx_pct=round(abs(rx_end - cxp), 3),
                ry_pct=round(abs(ry_end - cyp), 3),
                raw_x=cx,
                raw_y=cy,
            )
        rx = _safe_float(args.get("rx")) or 20.0
        ry = _safe_float(args.get("ry")) or 20.0
        rx_end, _ = _project_to_percent(cx + rx, cy, coord_space=eff_cs, frame=frame)
        _, ry_end = _project_to_percent(cx, cy + ry, coord_space=eff_cs, frame=frame)
        return ActionOverlay(
            kind="ellipse",
            verb=v,
            label=f"ellipse ({int(round(cx))}, {int(round(cy))}) rx={int(round(rx))} ry={int(round(ry))}",
            coord_space=eff_cs,
            ok=ok,
            error=error,
            x_pct=cxp,
            y_pct=cyp,
            rx_pct=round(abs(rx_end - cxp), 3),
            ry_pct=round(abs(ry_end - cyp), 3),
            raw_x=cx,
            raw_y=cy,
        )

    return None


def _build_frame_ref(run_dir: Path, ev: dict[str, Any]) -> FrameRef:
    rel_file = str(ev.get("file") or "").replace("\\", "/")
    abs_p = (run_dir / rel_file).resolve() if rel_file else run_dir
    exists = abs_p.is_file() if rel_file else False
    w = _safe_int(ev.get("width")) or 0
    h = _safe_int(ev.get("height")) or 0
    if (w <= 0 or h <= 0) and exists:
        w, h = _probe_image_size(abs_p)
    ts_str = str(ev.get("ts_str") or "")
    ts = _safe_float(ev.get("ts"))
    if ts is None or ts <= 0:
        ts = parse_ts_to_epoch(ts_str)
    return FrameRef(
        seq=_safe_int(ev.get("seq")) or 0,
        label=str(ev.get("label") or "frame"),
        file=rel_file,
        abs_path=str(abs_p),
        exists=exists,
        width=w,
        height=h,
        ts=ts,
        ts_str=ts_str,
    )


def _extract_usage_tokens(ev: dict[str, Any]) -> tuple[int | None, int | None, int | None, float | None]:
    """提取 `(reasoning_tokens, prompt_tokens, cached_tokens, cache_hit_rate)`。"""
    usage = ev.get("usage")
    usage_dict = usage if isinstance(usage, dict) else {}

    rtok = _safe_int(ev.get("reasoning_tokens"))
    if rtok is None:
        comp_det = usage_dict.get("completion_tokens_details")
        if isinstance(comp_det, dict):
            rtok = _safe_int(comp_det.get("reasoning_tokens"))

    ptok = _safe_int(usage_dict.get("prompt_tokens"))
    ctok = _safe_int(usage_dict.get("prompt_cache_hit_tokens"))
    if ctok is None:
        pdet = usage_dict.get("prompt_tokens_details")
        if isinstance(pdet, dict):
            ctok = _safe_int(pdet.get("cached_tokens"))

    hit_rate: float | None = None
    if ptok is not None and ptok > 0 and ctok is not None:
        hit_rate = round(max(0.0, min(1.0, ctok / float(ptok))), 4)
    return rtok, ptok, ctok, hit_rate


def _is_interrupted_fast_action(raw_text: str, results: list[ActionItem]) -> bool:
    low = (raw_text or "").lower()
    if "interrupted by user" in low or "# interrupted" in low:
        return True
    for r in results:
        if r.error and "interrupted" in r.error.lower():
            return True
    return False


def _summarize_fast_action_title(actions: list[ActionItem], raw_text: str, interrupted: bool) -> tuple[str, str]:
    if interrupted and not actions:
        return "快路径动作被用户中断", raw_text.strip() or "用户打断，尚未执行动作"
    if not actions:
        snippet = (raw_text or "noop").splitlines()[0][:64]
        return f"快路径输出：{snippet}", raw_text.strip()[:120]
    first = actions[0]
    if len(actions) == 1:
        title = f"{first.verb}"
        if first.refs:
            title += f" @{first.refs[0]}"
        elif first.overlay and first.overlay.raw_x is not None and first.overlay.raw_y is not None:
            title += f" ({int(round(first.overlay.raw_x))}, {int(round(first.overlay.raw_y))})"
        elif first.args.get("text"):
            title += f' "{str(first.args["text"])[:28]}"'
        elif first.args.get("keys"):
            title += f" {'+'.join(str(k) for k in first.args['keys'])}"
        elif first.args.get("ms") is not None:
            title += f" {first.args['ms']}ms"
        sub = first.error if (not first.ok and first.error) else first.raw
        if interrupted:
            title += "（后中断）"
        return title, (sub or "")[:140]
    verbs_joined = " + ".join(a.verb for a in actions[:3])
    if len(actions) > 3:
        verbs_joined += f" 等 {len(actions)} 条"
    failed = sum(1 for a in actions if not a.ok)
    suffix = f"（{failed} 条失败）" if failed else ""
    if interrupted:
        suffix += "（已中断）"
    return f"批量动作：{verbs_joined}{suffix}", " ; ".join(a.raw for a in actions[:2])[:140]


def load_run(
    run_dir: str | Path,
    *,
    coord_space: str = "auto",
) -> LoadedRun:
    """加载单个 `runs/<run_id>/` 目录，解析事件时间轴、关联前后帧与落点标注，并计算完整诊断指标。"""
    from .metrics import compute_run_summary

    path = Path(run_dir).expanduser().resolve()
    if path.is_file() and path.name in ("events.jsonl", "history.txt"):
        path = path.parent
    if not path.is_dir():
        raise FileNotFoundError(f"会话目录不存在：{path}")

    run_id = path.name
    events_path = path / "events.jsonl"
    history_path = path / "history.txt"

    source_format = "empty"
    raw_events: list[dict[str, Any]] = []
    corrupt_count = 0
    warnings: list[str] = []
    history_text_sample = ""
    reflection_summaries: list[tuple[str, int | None, str]] = []
    banner_ts = ""

    if events_path.is_file():
        raw_events, corrupt_count, warnings = _parse_events_jsonl(events_path)
        if raw_events:
            source_format = "events.jsonl"
            if history_path.is_file():
                reflection_summaries = _parse_history_reflection_summaries(history_path)
                try:
                    history_text_sample = history_path.read_text(encoding="utf-8", errors="replace")[:16000]
                except OSError:
                    pass

    if not raw_events and history_path.is_file():
        h_events, h_corrupt, h_warns, banner_ts = _parse_history_txt_as_events(history_path)
        if h_events:
            source_format = "history.txt"
            raw_events = h_events
            corrupt_count += h_corrupt
            warnings.extend(h_warns)
            try:
                history_text_sample = history_path.read_text(encoding="utf-8", errors="replace")[:16000]
            except OSError:
                pass
        elif events_path.is_file() and corrupt_count > 0:
            source_format = "events.jsonl"
        else:
            source_format = "empty"

    # 若既无 events.jsonl 也无有效 history.txt，但 frames/ 下有孤立截屏文件，兜底扫描
    frames_dir = path / "frames"
    if not raw_events and frames_dir.is_dir():
        img_files = sorted(
            [p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")],
            key=lambda p: p.name,
        )
        for idx, img in enumerate(img_files, start=1):
            w, h = _probe_image_size(img)
            raw_events.append(
                {
                    "idx": idx,
                    "event_id": f"frame_{idx}",
                    "ts": img.stat().st_mtime,
                    "ts_str": datetime.fromtimestamp(img.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                    "kind": "screenshot",
                    "label": "orphan_frame",
                    "seq": idx,
                    "width": w,
                    "height": h,
                    "file": f"frames/{img.name}",
                }
            )
        if raw_events:
            source_format = "frames_only"

    # 第一遍：收集所有截屏帧并检测坐标空间
    all_frames: list[FrameRef] = []
    frames_by_seq: dict[int, FrameRef] = {}
    event_frames: dict[int, FrameRef] = {}
    for pos, ev in enumerate(raw_events):
        if str(ev.get("kind") or "").lower() == "screenshot":
            fr = _build_frame_ref(path, ev)
            all_frames.append(fr)
            if fr.seq > 0:
                frames_by_seq[fr.seq] = fr
            event_frames[pos] = fr

    # 同时将 reflection 文本拼入线索以便识别坐标空间
    reflect_sample_parts = [history_text_sample]
    for ev in raw_events:
        if str(ev.get("kind") or "").lower() == "reflection":
            dec = ev.get("decision")
            if isinstance(dec, dict) and dec.get("next_action_plan"):
                reflect_sample_parts.append(str(dec["next_action_plan"])[:400])
    coord_space_resolved, coord_space_reason = _detect_coord_space(
        coord_space,
        raw_events,
        frames_by_seq,
        history_text_sample="\n".join(reflect_sample_parts),
    )

    # 第二遍：组装结构化时间轴步骤并精准关联前后帧
    steps: list[TimelineStep] = []
    turns: list[UserTurn] = []
    current_turn: UserTurn | None = None
    current_frame: FrameRef | None = None
    pending_think_frames: list[FrameRef] = []
    reflect_summary_cursor = 0

    first_ts = 0.0
    for ev in raw_events:
        t = _safe_float(ev.get("ts"))
        if t is None or t <= 0:
            t = parse_ts_to_epoch(str(ev.get("ts_str") or ""))
        if t > 0:
            first_ts = t
            break

    n_raw = len(raw_events)
    for pos, ev in enumerate(raw_events):
        kind = str(ev.get("kind") or "other").lower()
        ts_str = str(ev.get("ts_str") or "")
        ts_val = _safe_float(ev.get("ts"))
        if ts_val is None or ts_val <= 0:
            ts_val = parse_ts_to_epoch(ts_str)
        rel_s = round(max(0.0, ts_val - first_ts), 3) if (first_ts > 0 and ts_val > 0) else 0.0
        ev_idx = _safe_int(ev.get("idx")) or (pos + 1)
        ev_id = str(ev.get("event_id") or f"ev_{pos + 1}")

        if kind == "screenshot":
            fr = event_frames[pos]
            label_low = fr.label.lower()
            # 将 after_step_* 回填到上一个 fast_action 步骤的 after_frame
            if label_low.startswith("after_step") and steps:
                for prev in reversed(steps):
                    if prev.kind == "fast_action":
                        if prev.after_frame is None:
                            prev.after_frame = fr
                        break
                    if prev.kind == "user_input":
                        break
            elif label_low == "initial" and steps and steps[-1].kind == "user_input" and steps[-1].after_frame is None:
                steps[-1].after_frame = fr
            elif "during_think" in label_low:
                pending_think_frames.append(fr)
            elif steps and steps[-1].kind in ("bash", "watch") and steps[-1].after_frame is None:
                steps[-1].after_frame = fr
            elif source_format == "frames_only" or not steps:
                # 仅含截图的会话或会话开头无用户输入的孤立截图，保留在时间轴中可见
                steps.append(
                    TimelineStep(
                        index=len(steps) + 1,
                        event_idx=ev_idx,
                        event_id=ev_id,
                        turn_index=current_turn.turn_index if current_turn else 0,
                        turn_goal=current_turn.text if current_turn else "",
                        kind="screenshot",
                        ts=ts_val,
                        ts_str=ts_str,
                        rel_time_s=rel_s,
                        title=f"截屏 #{fr.seq} ({fr.label})",
                        subtitle=f"{fr.width}x{fr.height} · {fr.file}",
                        status="info",
                        before_frame=fr,
                        after_frame=fr,
                    )
                )
            current_frame = fr
            continue

        if kind == "user_input":
            source = str(ev.get("source") or "user")
            text = str(ev.get("text") or "").strip()
            is_partial = source.lower() == "voice_partial"
            if not is_partial:
                # 结束上一回合耗时
                if current_turn is not None and current_turn.ts > 0 and ts_val > current_turn.ts:
                    current_turn.duration_s = round(ts_val - current_turn.ts, 2)
                turn_idx = len(turns) + 1
                current_turn = UserTurn(
                    turn_index=turn_idx,
                    source=source,
                    text=text,
                    ts=ts_val,
                    ts_str=ts_str,
                )
                turns.append(current_turn)
            pending_think_frames.clear()

            # 向前瞻一个事件看是否有紧随的 initial 截屏
            next_initial: FrameRef | None = None
            if pos + 1 < n_raw and str(raw_events[pos + 1].get("kind") or "").lower() == "screenshot":
                cand = event_frames.get(pos + 1)
                if cand and cand.label.lower() == "initial":
                    next_initial = cand

            step_obj = TimelineStep(
                index=len(steps) + 1,
                event_idx=ev_idx,
                event_id=ev_id,
                turn_index=current_turn.turn_index if current_turn else 0,
                turn_goal=current_turn.text if current_turn else text,
                kind="user_input",
                ts=ts_val,
                ts_str=ts_str,
                rel_time_s=rel_s,
                title=("语音流式增量输入" if is_partial else f"回合 #{current_turn.turn_index if current_turn else 0} 用户指令"),
                subtitle=text[:140] or "(空输入)",
                status="info",
                before_frame=current_frame,
                after_frame=next_initial,
                raw_text=text,
                source=source,
                metadata={"is_partial": is_partial},
            )
            steps.append(step_obj)
            if current_turn is not None:
                if current_turn.first_step_index == 0:
                    current_turn.first_step_index = step_obj.index
                current_turn.last_step_index = step_obj.index
            continue

        if kind == "fast_action":
            step_num = _safe_int(ev.get("step"))
            ttft_ms = _safe_float(ev.get("ttft_ms"))
            raw_text = str(ev.get("raw") or "")
            raw_results = ev.get("results")
            action_items: list[ActionItem] = []

            if isinstance(raw_results, list) and raw_results:
                for r in raw_results:
                    if not isinstance(r, dict):
                        continue
                    r_raw = str(r.get("raw") or "")
                    r_verb = str(r.get("verb") or "").lower()
                    r_args = dict(r.get("args")) if isinstance(r.get("args"), dict) else {}
                    if not r_verb and r_raw:
                        parsed = parse_action_line(r_raw)
                        if parsed is not None:
                            r_verb = parsed.verb
                            if not r_args:
                                r_args = dict(parsed.args)
                    r_ok = bool(r.get("ok", True))
                    r_err = str(r["error"]) if r.get("error") is not None else None
                    r_elapsed = _safe_float(r.get("elapsed_ms")) or 0.0
                    r_sim = bool(r.get("simulated", False))
                    r_ts = str(r.get("ts") or ts_str)
                    refs = _extract_refs(r_args, r_raw)
                    uses_ref = bool(refs)
                    is_pointer = r_verb in POINTER_ACTION_VERBS
                    is_stale = (not r_ok) and bool(r_err and _STALE_REF_ERR_RE.search(r_err))
                    overlay = build_action_overlay(
                        r_verb,
                        r_args,
                        ok=r_ok,
                        error=r_err,
                        coord_space=coord_space_resolved,
                        frame=current_frame,
                    )
                    action_items.append(
                        ActionItem(
                            raw=r_raw,
                            verb=r_verb or "unknown",
                            args=r_args,
                            ok=r_ok,
                            error=r_err,
                            elapsed_ms=r_elapsed,
                            simulated=r_sim,
                            ts_str=r_ts,
                            uses_ref=uses_ref,
                            refs=refs,
                            is_pointer_action=is_pointer,
                            is_stale_ref=is_stale,
                            overlay=overlay,
                        )
                    )
            elif raw_text.strip() and not raw_text.strip().startswith("#"):
                # 若 results 为空但 raw 有可执行行，尝试容错解析
                for ln in raw_text.splitlines():
                    parsed = parse_action_line(ln)
                    if parsed is not None:
                        refs = _extract_refs(parsed.args, parsed.raw)
                        overlay = build_action_overlay(
                            parsed.verb,
                            parsed.args,
                            ok=True,
                            error=None,
                            coord_space=coord_space_resolved,
                            frame=current_frame,
                        )
                        action_items.append(
                            ActionItem(
                                raw=parsed.raw,
                                verb=parsed.verb,
                                args=dict(parsed.args),
                                ok=True,
                                error=None,
                                elapsed_ms=0.0,
                                ts_str=ts_str,
                                uses_ref=bool(refs),
                                refs=refs,
                                is_pointer_action=parsed.verb in POINTER_ACTION_VERBS,
                                is_stale_ref=False,
                                overlay=overlay,
                            )
                        )

            interrupted = _is_interrupted_fast_action(raw_text, action_items)
            has_err = any(not a.ok for a in action_items)
            status = "error" if has_err else ("warning" if interrupted else "ok")
            title, subtitle = _summarize_fast_action_title(action_items, raw_text, interrupted)
            total_exec_ms = round(sum(a.elapsed_ms for a in action_items), 2)

            is_ops_group = bool(
                raw_text.lstrip().lower().startswith("ops_group")
                or ev.get("ops_group")
                or any(a.verb == "ops_group" for a in action_items)
            )
            screenshot_omitted = bool(ev.get("screenshot_omitted"))
            step_meta: dict[str, Any] = {}
            if is_ops_group:
                step_meta["ops_group"] = True
                step_meta["ops_group_substeps"] = len(action_items)
            if screenshot_omitted:
                step_meta["screenshot_omitted"] = True

            step_obj = TimelineStep(
                index=len(steps) + 1,
                event_idx=ev_idx,
                event_id=ev_id,
                turn_index=current_turn.turn_index if current_turn else 0,
                turn_goal=current_turn.text if current_turn else "",
                kind="fast_action",
                step_num=step_num,
                ts=ts_val,
                ts_str=ts_str,
                rel_time_s=rel_s,
                title=title,
                subtitle=subtitle,
                status=status,
                ttft_ms=ttft_ms,
                elapsed_ms=total_exec_ms,
                before_frame=current_frame,
                after_frame=None,
                extra_frames=list(pending_think_frames),
                raw_text=raw_text,
                actions=action_items,
                interrupted=interrupted,
                metadata=step_meta,
            )
            pending_think_frames.clear()
            steps.append(step_obj)

            if current_turn is not None:
                current_turn.step_count += 1
                current_turn.action_count += len(action_items)
                current_turn.failed_action_count += sum(1 for a in action_items if not a.ok)
                if any(a.verb == "done" and a.ok for a in action_items):
                    current_turn.completed = True
                if interrupted:
                    current_turn.interrupted = True
                current_turn.last_step_index = step_obj.index
            continue

        if kind == "reflection":
            step_num = _safe_int(ev.get("step"))
            elapsed_ms = _safe_float(ev.get("elapsed_ms")) or 0.0
            decision = ev.get("decision") if isinstance(ev.get("decision"), dict) else {}
            rtok, ptok, ctok, hit_rate = _extract_usage_tokens(ev)
            plan = str(decision.get("next_action_plan") or "").strip()
            task_completed = bool(decision.get("task_completed", False))
            should_continue = bool(decision.get("should_continue", False))
            interrupted = "interrupted by user" in plan.lower()

            # 尝试匹配 history.txt 中的 low_think_summary（优先对比 ts_str 本地时间，避免时区或合成 ts 偏差）
            rsummary = str(ev.get("reasoning_summary") or "")
            if not rsummary and reflection_summaries and reflect_summary_cursor < len(reflection_summaries):
                ev_local_epoch = parse_ts_to_epoch(ts_str) if ts_str else ts_val
                for cand_i in range(reflect_summary_cursor, len(reflection_summaries)):
                    hts, hstep, hsum = reflection_summaries[cand_i]
                    dt_diff = abs(parse_ts_to_epoch(hts) - ev_local_epoch) if ev_local_epoch > 0 else 0.0
                    if (hstep is None or step_num is None or hstep == step_num) and dt_diff <= 3.0:
                        rsummary = hsum
                        reflect_summary_cursor = cand_i + 1
                        break

            if task_completed:
                title = f"慢路径反思（第 {step_num or '-'} 步）：判定任务完成"
            elif interrupted:
                title = f"慢路径反思（第 {step_num or '-'} 步）：用户中断"
            elif plan.lower().startswith(("run_bash ", "bash ")):
                title = f"慢路径反思（第 {step_num or '-'} 步）：调度 Bash 诊断"
            elif plan.lower().startswith(("recall_history", "search_history")):
                title = f"慢路径反思（第 {step_num or '-'} 步）：回忆历史上下文"
            else:
                title = f"慢路径反思（第 {step_num or '-'} 步）：规划下一步"

            subtitle = plan[:140] if plan else ("任务已完成，停止继续执行" if task_completed else "无后续计划")
            status = "warning" if interrupted else ("ok" if task_completed else "info")

            think_frames = list(pending_think_frames)
            pending_think_frames.clear()
            after_fr = think_frames[-1] if think_frames else current_frame

            step_obj = TimelineStep(
                index=len(steps) + 1,
                event_idx=ev_idx,
                event_id=ev_id,
                turn_index=current_turn.turn_index if current_turn else 0,
                turn_goal=current_turn.text if current_turn else "",
                kind="reflection",
                step_num=step_num,
                ts=ts_val,
                ts_str=ts_str,
                rel_time_s=rel_s,
                title=title,
                subtitle=subtitle,
                status=status,
                elapsed_ms=elapsed_ms,
                before_frame=current_frame,
                after_frame=after_fr,
                extra_frames=think_frames,
                raw_text=plan,
                decision=decision,
                reasoning_summary=rsummary,
                reasoning_tokens=rtok,
                usage=dict(ev.get("usage")) if isinstance(ev.get("usage"), dict) else {},
                prompt_tokens=ptok,
                cached_tokens=ctok,
                cache_hit_rate=hit_rate,
                interrupted=interrupted,
            )
            steps.append(step_obj)
            if current_turn is not None:
                current_turn.reflection_count += 1
                if task_completed:
                    current_turn.completed = True
                if interrupted:
                    current_turn.interrupted = True
                current_turn.last_step_index = step_obj.index
            continue

        if kind == "bash":
            cmd = str(ev.get("command") or "")
            exit_code = _safe_int(ev.get("exit_code"))
            if exit_code is None:
                exit_code = 0
            blocked = bool(ev.get("blocked", False))
            elapsed_ms = _safe_float(ev.get("elapsed_ms")) or 0.0
            stdout = str(ev.get("stdout") or "")
            stderr = str(ev.get("stderr") or "")
            if blocked:
                title = "Bash 命令被安全策略拦截"
                status = "error"
            elif exit_code != 0:
                title = f"Bash 执行失败（退出码 {exit_code}）"
                status = "error"
            else:
                title = "Bash 命令执行成功"
                status = "ok"

            step_obj = TimelineStep(
                index=len(steps) + 1,
                event_idx=ev_idx,
                event_id=ev_id,
                turn_index=current_turn.turn_index if current_turn else 0,
                turn_goal=current_turn.text if current_turn else "",
                kind="bash",
                ts=ts_val,
                ts_str=ts_str,
                rel_time_s=rel_s,
                title=title,
                subtitle=cmd[:140],
                status=status,
                elapsed_ms=elapsed_ms,
                before_frame=current_frame,
                after_frame=current_frame,
                raw_text=cmd,
                bash_command=cmd,
                bash_exit_code=exit_code,
                bash_blocked=blocked,
                bash_stdout=stdout,
                bash_stderr=stderr,
            )
            steps.append(step_obj)
            if current_turn is not None:
                current_turn.bash_count += 1
                current_turn.last_step_index = step_obj.index
            continue

        if kind == "recall":
            rng = str(ev.get("range") or "")
            kw = str(ev.get("keyword") or "")
            matched = _safe_int(ev.get("matched_lines")) or 0
            attached = _safe_int(ev.get("attached_frames")) or 0
            step_obj = TimelineStep(
                index=len(steps) + 1,
                event_idx=ev_idx,
                event_id=ev_id,
                turn_index=current_turn.turn_index if current_turn else 0,
                turn_goal=current_turn.text if current_turn else "",
                kind="recall",
                ts=ts_val,
                ts_str=ts_str,
                rel_time_s=rel_s,
                title=f"历史记忆回忆（{matched} 行 / {attached} 帧）",
                subtitle=f"范围：{rng}" + (f" · 关键词：{kw}" if kw else ""),
                status="info",
                before_frame=current_frame,
                after_frame=current_frame,
                metadata={
                    "range": rng,
                    "keyword": kw,
                    "matched_lines": matched,
                    "attached_frames": attached,
                },
            )
            steps.append(step_obj)
            if current_turn is not None:
                current_turn.last_step_index = step_obj.index
            continue

        if kind == "eviction":
            evicted = _safe_int(ev.get("evicted")) or 0
            kept = _safe_int(ev.get("kept")) or 0
            est_tokens = _safe_int(ev.get("est_tokens")) or 0
            step_obj = TimelineStep(
                index=len(steps) + 1,
                event_idx=ev_idx,
                event_id=ev_id,
                turn_index=current_turn.turn_index if current_turn else 0,
                turn_goal=current_turn.text if current_turn else "",
                kind="eviction",
                ts=ts_val,
                ts_str=ts_str,
                rel_time_s=rel_s,
                title=f"上下文滑动淘汰（释放 {evicted} 项 / 保留 {kept} 项）",
                subtitle=f"估算 Token：{est_tokens}",
                status="info",
                before_frame=current_frame,
                after_frame=current_frame,
                metadata={"evicted": evicted, "kept": kept, "est_tokens": est_tokens},
            )
            steps.append(step_obj)
            if current_turn is not None:
                current_turn.last_step_index = step_obj.index
            continue

        # 兼容 summary / watch / interrupted / 其他扩展事件类型
        text_body = str(ev.get("text") or ev.get("summary") or ev.get("reason") or ev.get("message") or "").strip()
        is_interrupted_ev = kind in ("interrupted", "task.stopped", "interrupt")
        if kind == "summary":
            title = "会话摘要事件"
            status = "info"
        elif kind == "watch":
            title = "主动屏幕观察事件（Watch）"
            status = "info"
        elif is_interrupted_ev:
            title = "任务被中断/取消"
            status = "warning"
        else:
            title = f"系统事件：{kind}"
            status = "error" if (kind == "error" or ev.get("error")) else "info"

        step_obj = TimelineStep(
            index=len(steps) + 1,
            event_idx=ev_idx,
            event_id=ev_id,
            turn_index=current_turn.turn_index if current_turn else 0,
            turn_goal=current_turn.text if current_turn else "",
            kind=kind if kind in ("summary", "watch", "interrupted") else ("interrupted" if is_interrupted_ev else "other"),
            ts=ts_val,
            ts_str=ts_str,
            rel_time_s=rel_s,
            title=title,
            subtitle=text_body[:140] or json.dumps(ev, ensure_ascii=False)[:120],
            status=status,
            before_frame=current_frame,
            after_frame=current_frame,
            raw_text=text_body,
            interrupted=is_interrupted_ev,
            metadata={k: v for k, v in ev.items() if k not in ("idx", "event_id", "writer_id", "ts", "ts_str", "kind")},
        )
        steps.append(step_obj)
        if current_turn is not None:
            if is_interrupted_ev:
                current_turn.interrupted = True
            current_turn.last_step_index = step_obj.index

    # 补齐最后一个回合的耗时
    if current_turn is not None and current_turn.ts > 0 and steps:
        last_ts = max((s.ts for s in steps if s.ts > 0), default=current_turn.ts)
        if last_ts >= current_turn.ts:
            current_turn.duration_s = round(last_ts - current_turn.ts, 2)

    loaded = LoadedRun(
        run_id=run_id,
        run_dir=str(path),
        source_format=source_format,
        coord_space_requested=_normalize_coord_space_arg(coord_space),
        coord_space_resolved=coord_space_resolved,
        coord_space_reason=coord_space_reason,
        corrupt_line_count=corrupt_count,
        parse_warnings=warnings,
        frames=all_frames,
        turns=turns,
        steps=steps,
    )
    loaded.summary = compute_run_summary(loaded, fallback_started_at=banner_ts)
    return loaded
