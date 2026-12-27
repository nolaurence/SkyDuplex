"""零外部依赖自包含中文 HTML 诊断回放报告与批量汇总总览生成器。"""
from __future__ import annotations

import base64
import html
import io
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import BatchDiagnosticsSummary, FrameRef, LoadedRun


def _safe_json_for_script(obj: Any) -> str:
    """将对象安全序列化为可内联在 `<script>` 标签中的 JSON 字符串（防止 `</script>` 注入与行分隔符破坏）。"""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _encode_frame_image(
    frame: FrameRef,
    *,
    embed_images: bool,
    max_image_width: int,
    output_dir: Path | None,
) -> tuple[str, int, int]:
    """根据嵌入/外链模式准备帧图片资源，返回 `(src, width, height)`。"""
    w, h = frame.width, frame.height
    if not frame.exists or not frame.abs_path:
        return "", w, h

    src_path = Path(frame.abs_path)
    if not src_path.is_file():
        return "", w, h

    if not embed_images:
        if output_dir is not None:
            try:
                rel = os.path.relpath(src_path, output_dir.resolve())
                return Path(rel).as_posix(), w, h
            except ValueError:
                pass
        return src_path.as_uri(), w, h

    # Base64 Data URI 内嵌模式（可选等比缩放控制单文件体积）
    suffix = src_path.suffix.lower()
    mime = "image/png" if suffix == ".png" else ("image/webp" if suffix == ".webp" else "image/jpeg")
    try:
        raw_bytes = src_path.read_bytes()
    except OSError:
        return "", w, h

    if max_image_width > 0:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw_bytes)) as im:
                orig_w, orig_h = im.size
                if w <= 0 or h <= 0:
                    w, h = orig_w, orig_h
                if orig_w > max_image_width:
                    scale = max_image_width / float(orig_w)
                    new_w = max(1, int(round(orig_w * scale)))
                    new_h = max(1, int(round(orig_h * scale)))
                    resized = im.convert("RGB").resize((new_w, new_h), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    resized.save(buf, format="JPEG", quality=78, optimize=True)
                    raw_bytes = buf.getvalue()
                    mime = "image/jpeg"
        except Exception:
            # 图片损坏或非标准格式时直接回退原字节
            pass

    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}", w, h


def _build_run_payload(
    loaded: LoadedRun,
    *,
    embed_images: bool = True,
    max_image_width: int = 960,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """构建内嵌至单会话 HTML 的轻量去重 JSON 数据包。"""
    frame_catalog: dict[str, dict[str, Any]] = {}

    def register_frame(fr: FrameRef | None) -> str | None:
        if fr is None:
            return None
        key = fr.file or f"seq_{fr.seq}_{fr.label}"
        if key not in frame_catalog:
            src, w, h = _encode_frame_image(
                fr,
                embed_images=embed_images,
                max_image_width=max_image_width,
                output_dir=output_dir,
            )
            frame_catalog[key] = {
                "key": key,
                "seq": fr.seq,
                "label": fr.label,
                "file": fr.file,
                "exists": fr.exists and bool(src),
                "width": w or 1280,
                "height": h or 720,
                "ts_str": fr.ts_str,
                "src": src,
            }
        return key

    # 先登记所有步骤引用的帧，保证去重
    steps_payload: list[dict[str, Any]] = []
    for st in loaded.steps:
        b_key = register_frame(st.before_frame)
        a_key = register_frame(st.after_frame)
        extra_keys: list[str] = []
        for ef in st.extra_frames:
            ek = register_frame(ef)
            if ek and ek not in extra_keys:
                extra_keys.append(ek)
        steps_payload.append(
            {
                "index": st.index,
                "event_idx": st.event_idx,
                "event_id": st.event_id,
                "turn_index": st.turn_index,
                "turn_goal": st.turn_goal,
                "kind": st.kind,
                "step_num": st.step_num,
                "ts": st.ts,
                "ts_str": st.ts_str,
                "rel_time_s": st.rel_time_s,
                "title": st.title,
                "subtitle": st.subtitle,
                "status": st.status,
                "ttft_ms": st.ttft_ms,
                "elapsed_ms": st.elapsed_ms,
                "before_frame": b_key,
                "after_frame": a_key,
                "extra_frames": extra_keys,
                "raw_text": st.raw_text,
                "source": st.source,
                "actions": [a.to_dict() for a in st.actions],
                "decision": st.decision,
                "reasoning_summary": st.reasoning_summary,
                "reasoning_tokens": st.reasoning_tokens,
                "usage": st.usage,
                "prompt_tokens": st.prompt_tokens,
                "cached_tokens": st.cached_tokens,
                "cache_hit_rate": st.cache_hit_rate,
                "bash_command": st.bash_command,
                "bash_exit_code": st.bash_exit_code,
                "bash_blocked": st.bash_blocked,
                "bash_stdout": st.bash_stdout,
                "bash_stderr": st.bash_stderr,
                "interrupted": st.interrupted,
                "failure_categories": list(st.failure_categories),
                "metadata": st.metadata,
            }
        )

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "embed_images": embed_images,
        "run_id": loaded.run_id,
        "run_dir": loaded.run_dir,
        "source_format": loaded.source_format,
        "coord_space_requested": loaded.coord_space_requested,
        "coord_space_resolved": loaded.coord_space_resolved,
        "coord_space_reason": loaded.coord_space_reason,
        "summary": loaded.summary.to_dict() if loaded.summary else {},
        "turns": [t.to_dict() for t in loaded.turns],
        "steps": steps_payload,
        "frames": frame_catalog,
    }


_SHARED_THEME_CSS = r"""
:root, [data-theme="dark"] {
  --bg: #0b101b;
  --bg-elev: #121929;
  --bg-panel: #161f33;
  --bg-subtle: #1c2740;
  --bg-hover: #223050;
  --border: #263453;
  --border-strong: #374a75;
  --text: #e6edf7;
  --text-muted: #93a4c3;
  --text-dim: #6c7ea1;
  --accent: #38bdf8;
  --accent-soft: rgba(56, 189, 248, 0.14);
  --ok: #34d399;
  --ok-soft: rgba(52, 211, 153, 0.14);
  --warn: #fbbf24;
  --warn-soft: rgba(251, 191, 36, 0.16);
  --err: #fb7185;
  --err-soft: rgba(251, 113, 133, 0.16);
  --purple: #a78bfa;
  --purple-soft: rgba(167, 139, 250, 0.16);
  --code-bg: #0c1220;
  --shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
}
[data-theme="light"] {
  --bg: #f3f6fb;
  --bg-elev: #ffffff;
  --bg-panel: #ffffff;
  --bg-subtle: #eef3fa;
  --bg-hover: #e3ecf8;
  --border: #d5dfee;
  --border-strong: #b6c6de;
  --text: #111c33;
  --text-muted: #4b5d7a;
  --text-dim: #7384a1;
  --accent: #0284c7;
  --accent-soft: rgba(2, 132, 199, 0.11);
  --ok: #059669;
  --ok-soft: rgba(5, 150, 105, 0.12);
  --warn: #d97706;
  --warn-soft: rgba(217, 119, 6, 0.13);
  --err: #e11d48;
  --err-soft: rgba(225, 29, 72, 0.12);
  --purple: #7c3aed;
  --purple-soft: rgba(124, 58, 237, 0.12);
  --code-bg: #f5f7fc;
  --shadow: 0 8px 24px rgba(15, 23, 42, 0.08);
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; font-size: 14px; line-height: 1.5; }
code, pre, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
button, select, input { font-family: inherit; color: inherit; }
.topbar { position: sticky; top: 0; z-index: 30; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 20px; background: var(--bg-elev); border-bottom: 1px solid var(--border); box-shadow: var(--shadow); }
.brand { display: flex; align-items: center; gap: 12px; min-width: 0; }
.brand-logo { width: 34px; height: 34px; border-radius: 10px; background: linear-gradient(135deg, #0ea5e9, #6366f1); display: flex; align-items: center; justify-content: center; color: #fff; font-weight: 700; font-size: 15px; flex-shrink: 0; }
.brand-title { font-size: 16px; font-weight: 700; letter-spacing: 0.2px; }
.brand-sub { font-size: 12px; color: var(--text-muted); display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 2px; }
.topbar-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.badge { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; border: 1px solid transparent; white-space: nowrap; }
.badge-info { background: var(--accent-soft); color: var(--accent); border-color: rgba(56,189,248,0.28); }
.badge-ok { background: var(--ok-soft); color: var(--ok); border-color: rgba(52,211,153,0.28); }
.badge-warn { background: var(--warn-soft); color: var(--warn); border-color: rgba(251,191,36,0.3); }
.badge-err { background: var(--err-soft); color: var(--err); border-color: rgba(251,113,133,0.32); }
.badge-purple { background: var(--purple-soft); color: var(--purple); border-color: rgba(167,139,250,0.3); }
.badge-neutral { background: var(--bg-subtle); color: var(--text-muted); border-color: var(--border); }
.btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; padding: 6px 12px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg-subtle); color: var(--text); font-size: 12px; font-weight: 600; cursor: pointer; transition: all 0.15s ease; }
.btn:hover { background: var(--bg-hover); border-color: var(--border-strong); }
.btn-primary { background: var(--accent); color: #06131f; border-color: var(--accent); }
.btn-primary:hover { filter: brightness(1.08); background: var(--accent); }
.btn-sm { padding: 4px 9px; font-size: 12px; }
.btn.active { background: var(--accent-soft); color: var(--accent); border-color: var(--accent); }
.container { max-width: 1720px; margin: 0 auto; padding: 16px 20px 36px; }
.kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin-bottom: 16px; }
.kpi-card { background: var(--bg-panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; position: relative; overflow: hidden; }
.kpi-card::before { content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 3px; background: var(--accent); opacity: 0.85; }
.kpi-card.ok::before { background: var(--ok); }
.kpi-card.warn::before { background: var(--warn); }
.kpi-card.err::before { background: var(--err); }
.kpi-card.purple::before { background: var(--purple); }
.kpi-label { font-size: 12px; color: var(--text-muted); margin-bottom: 6px; display: flex; justify-content: space-between; align-items: center; }
.kpi-value { font-size: 24px; font-weight: 700; letter-spacing: -0.5px; line-height: 1.2; }
.kpi-sub { font-size: 12px; color: var(--text-muted); margin-top: 6px; }
.panel { background: var(--bg-panel); border: 1px solid var(--border); border-radius: 12px; overflow: hidden; }
.panel-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 11px 16px; border-bottom: 1px solid var(--border); background: var(--bg-elev); }
.panel-title { font-size: 14px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
.panel-body { padding: 14px 16px; }
.alert-banner { margin-bottom: 14px; padding: 10px 14px; border-radius: 10px; border: 1px solid rgba(251, 191, 36, 0.35); background: var(--warn-soft); color: var(--warn); font-size: 12px; }
.empty-box { padding: 36px 20px; text-align: center; color: var(--text-muted); font-size: 13px; }
table.data-table { width: 100%; border-collapse: collapse; font-size: 12px; }
table.data-table th, table.data-table td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
table.data-table th { color: var(--text-muted); font-weight: 600; background: var(--bg-elev); position: sticky; top: 0; }
table.data-table tr:hover td { background: var(--bg-subtle); }
.bar-track { height: 8px; border-radius: 999px; background: var(--bg-subtle); overflow: hidden; }
.bar-fill { height: 100%; border-radius: 999px; background: var(--accent); }
.bar-fill.ok { background: var(--ok); }
.bar-fill.warn { background: var(--warn); }
.bar-fill.err { background: var(--err); }
.bar-fill.purple { background: var(--purple); }
"""

_RUN_REPORT_CSS = r"""
.controls-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 10px 16px; background: var(--bg-elev); border-bottom: 1px solid var(--border); }
.playback-group, .filter-group { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.scrubber-wrap { display: flex; align-items: center; gap: 10px; flex: 1 1 240px; min-width: 200px; }
.scrubber-wrap input[type="range"] { flex: 1; accent-color: var(--accent); cursor: pointer; }
.select-ctl, .input-ctl { background: var(--bg-subtle); border: 1px solid var(--border); border-radius: 8px; padding: 5px 10px; font-size: 12px; outline: none; }
.select-ctl:focus, .input-ctl:focus { border-color: var(--accent); }
.workspace { display: grid; grid-template-columns: 310px minmax(420px, 1.35fr) minmax(340px, 1fr); gap: 14px; margin-bottom: 18px; align-items: start; }
@media (max-width: 1280px) { .workspace { grid-template-columns: 280px 1fr; } .detail-panel { grid-column: 1 / -1; } }
@media (max-width: 860px) { .workspace { grid-template-columns: 1fr; } }
.timeline-list { max-height: 670px; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
.tl-item { display: flex; flex-direction: column; gap: 4px; padding: 9px 10px 9px 12px; border-radius: 9px; border: 1px solid var(--border); background: var(--bg-elev); cursor: pointer; position: relative; transition: all 0.12s ease; text-align: left; width: 100%; }
.tl-item::before { content: ""; position: absolute; left: 0; top: 6px; bottom: 6px; width: 3px; border-radius: 2px; background: var(--accent); }
.tl-item.status-ok::before { background: var(--ok); }
.tl-item.status-error::before { background: var(--err); }
.tl-item.status-warning::before { background: var(--warn); }
.tl-item.kind-reflection::before { background: var(--purple); }
.tl-item:hover { background: var(--bg-subtle); border-color: var(--border-strong); }
.tl-item.active { background: var(--accent-soft); border-color: var(--accent); box-shadow: inset 0 0 0 1px var(--accent); }
.tl-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11px; color: var(--text-muted); }
.tl-title { font-size: 12.5px; font-weight: 600; color: var(--text); word-break: break-word; }
.tl-sub { font-size: 11.5px; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.stage-tabs { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 14px; border-bottom: 1px solid var(--border); background: var(--bg-elev); }
.stage-box { padding: 14px; background: #070b14; min-height: 360px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; }
[data-theme="light"] .stage-box { background: #e8eef7; }
.stage-canvas { position: relative; display: inline-block; max-width: 100%; line-height: 0; border-radius: 8px; overflow: hidden; border: 1px solid var(--border-strong); box-shadow: var(--shadow); }
.stage-canvas img { display: block; max-width: 100%; max-height: 540px; width: auto; height: auto; user-select: none; }
.stage-canvas svg { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; }
.stage-meta { font-size: 12px; color: var(--text-muted); display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: center; }
.detail-body { max-height: 670px; overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 12px; }
.detail-block { background: var(--bg-elev); border: 1px solid var(--border); border-radius: 10px; padding: 11px 12px; }
.detail-block-title { font-size: 12px; font-weight: 700; color: var(--text-muted); margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; }
.kv-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 12px; font-size: 12px; }
.kv-item { display: flex; justify-content: space-between; gap: 8px; border-bottom: 1px dashed var(--border); padding-bottom: 4px; }
.kv-k { color: var(--text-muted); }
.kv-v { font-weight: 600; text-align: right; word-break: break-word; }
.code-box { background: var(--code-bg); border: 1px solid var(--border); border-radius: 8px; padding: 9px 10px; font-size: 12px; overflow-x: auto; white-space: pre-wrap; word-break: break-word; margin: 0; max-height: 240px; overflow-y: auto; }
.action-card { border: 1px solid var(--border); border-radius: 8px; padding: 9px 10px; background: var(--bg-panel); display: flex; flex-direction: column; gap: 6px; }
.action-card.failed { border-color: rgba(251, 113, 133, 0.55); background: var(--err-soft); }
.action-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; }
.err-text { color: var(--err); font-size: 12px; font-weight: 600; word-break: break-word; }
details.fold { border: 1px solid var(--border); border-radius: 8px; background: var(--bg-panel); }
details.fold summary { padding: 8px 10px; cursor: pointer; font-size: 12px; font-weight: 600; color: var(--text-muted); }
details.fold[open] summary { border-bottom: 1px solid var(--border); }
details.fold .fold-inner { padding: 8px 10px; }
.analytics-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin-bottom: 16px; }
@media (max-width: 1024px) { .analytics-grid { grid-template-columns: 1fr; } }
.chart-svg { width: 100%; height: auto; display: block; }
.ring-row { display: flex; flex-wrap: wrap; align-items: center; gap: 18px; margin-bottom: 12px; }
.ring-card { display: flex; align-items: center; gap: 12px; background: var(--bg-elev); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; flex: 1 1 200px; }
.fail-bars { display: flex; flex-direction: column; gap: 10px; margin-bottom: 14px; }
.fail-bar-item { display: flex; flex-direction: column; gap: 4px; }
.fail-bar-head { display: flex; justify-content: space-between; font-size: 12px; }
.jump-btn { padding: 2px 8px; border-radius: 6px; border: 1px solid var(--accent); background: var(--accent-soft); color: var(--accent); font-size: 11px; font-weight: 600; cursor: pointer; }
.jump-btn:hover { background: var(--accent); color: #05131f; }
.table-scroll { max-height: 290px; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px; }
.kbd { display: inline-block; padding: 1px 5px; border-radius: 4px; border: 1px solid var(--border-strong); background: var(--bg-subtle); font-size: 11px; font-family: ui-monospace, monospace; }
.toggle-label { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--text-muted); cursor: pointer; user-select: none; }
"""


_RUN_REPORT_JS = r"""
(function() {
  const DATA = window.__SKYDUPLEX_REPORT__;
  const steps = DATA.steps || [];
  const turns = DATA.turns || [];
  const frames = DATA.frames || {};
  const summary = DATA.summary || {};

  const state = {
    filtered: steps.slice(),
    currentPos: 0,
    frameView: 'auto', // auto | before | after | extra:<idx>
    showOverlay: true,
    playing: false,
    speed: 1,
    timerId: null,
    turnFilter: 'all',
    kindFilter: 'all',
    searchText: '',
    failureCatFilter: 'all'
  };

  function esc(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function fmtPct(v) { return (v == null || isNaN(v)) ? '—' : (v * 100).toFixed(1) + '%'; }
  function fmtMs(v) { return (v == null || isNaN(v)) ? '—' : (v >= 1000 ? (v / 1000).toFixed(2) + 's' : Math.round(v) + 'ms'); }
  function fmtSec(v) {
    if (v == null || isNaN(v)) return '—';
    if (v < 60) return v.toFixed(1) + 's';
    const m = Math.floor(v / 60), s = (v % 60).toFixed(1);
    return m + 'm ' + s + 's';
  }
  function kindLabel(kind) {
    const map = {
      user_input: '用户输入',
      fast_action: '快路径动作',
      reflection: '慢路径反思',
      bash: 'Bash 命令',
      recall: '历史回忆',
      eviction: '上下文淘汰',
      screenshot: '截屏帧',
      summary: '会话摘要',
      watch: '主动观察',
      interrupted: '任务中断',
      other: '系统事件'
    };
    return map[kind] || kind;
  }
  function kindBadgeClass(kind, status) {
    if (status === 'error') return 'badge-err';
    if (status === 'warning') return 'badge-warn';
    if (kind === 'reflection') return 'badge-purple';
    if (kind === 'fast_action') return 'badge-ok';
    if (kind === 'bash') return 'badge-info';
    return 'badge-neutral';
  }

  // 主题切换
  const rootEl = document.documentElement;
  function applyTheme(t) {
    rootEl.setAttribute('data-theme', t);
    const btn = document.getElementById('themeBtn');
    if (btn) btn.textContent = t === 'dark' ? '☀ 切换亮色' : '☾ 切换暗色';
    try { localStorage.setItem('skyduplex_diag_theme', t); } catch (_) {}
  }
  let initTheme = 'dark';
  try {
    const saved = localStorage.getItem('skyduplex_diag_theme');
    if (saved === 'light' || saved === 'dark') initTheme = saved;
  } catch (_) {}
  applyTheme(initTheme);
  document.getElementById('themeBtn').addEventListener('click', function() {
    applyTheme(rootEl.getAttribute('data-theme') === 'dark' ? 'light' : 'dark');
  });

  // 导出指标 JSON
  document.getElementById('exportJsonBtn').addEventListener('click', function() {
    const blob = new Blob([JSON.stringify(summary, null, 2)], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = (DATA.run_id || 'run') + '_diagnostics.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function() { URL.revokeObjectURL(url); }, 1000);
  });

  // 渲染顶部告警（若有损坏行/缺失帧）
  function renderWarnings() {
    const box = document.getElementById('warningsBox');
    const warns = (summary.parse_warnings || []).slice();
    if ((summary.missing_frame_count || 0) > 0) {
      warns.unshift('检测到 ' + summary.missing_frame_count + ' 张日志引用的截屏文件在磁盘上缺失，回放时将自动降级显示占位提示。');
    }
    if (!warns.length) { box.style.display = 'none'; return; }
    box.style.display = 'block';
    box.innerHTML = '<strong>解析提示（已容错跳过）：</strong> ' + warns.slice(0, 5).map(esc).join(' ｜ ') +
      (warns.length > 5 ? ' 等共 ' + warns.length + ' 条' : '');
  }

  // 渲染 KPI 卡片
  function renderKPIs() {
    const uia = summary.uia_refs || {};
    const ref = summary.reflection || {};
    const lat = ref.latency || {};
    const ttft = summary.ttft || {};
    const fail = summary.failures || {};
    const topFail = (fail.categories && fail.categories.length) ? fail.categories[0].category + ' (' + fail.categories[0].count + ')' : '无失败或中断';

    const cards = [
      {
        cls: '',
        label: '回合 / 步骤 / 截屏',
        val: (summary.turn_count || 0) + ' 回合 · ' + (summary.step_count || 0) + ' 步',
        sub: '截屏 ' + (summary.screenshot_count || 0) + ' 帧 · 总时长 ' + fmtSec(summary.duration_s || 0)
      },
      {
        cls: (summary.action_failed || 0) > 0 ? 'warn' : 'ok',
        label: '动作成功率',
        val: fmtPct(summary.action_success_rate),
        sub: '成功 ' + (summary.action_success || 0) + ' / 总计 ' + (summary.action_total || 0) + ' · TTFT P50 ' + fmtMs(ttft.p50_ms)
      },
      {
        cls: (uia.stale_ref_count || 0) > 0 ? 'err' : 'purple',
        label: 'UIA @eN 命中率 / 采用率',
        val: fmtPct(uia.ref_hit_rate) + ' / ' + fmtPct(uia.ref_adoption_rate),
        sub: '引用 ' + (uia.ref_action_total || 0) + ' · 纯坐标 ' + (uia.coord_only_action_total || 0) + ' · STALE_REF ' + (uia.stale_ref_count || 0)
      },
      {
        cls: 'purple',
        label: '慢路径反思 P50 / P95',
        val: fmtMs(lat.p50_ms) + ' / ' + fmtMs(lat.p95_ms),
        sub: '共 ' + (lat.count || 0) + ' 次反思 · 均值 ' + fmtMs(lat.mean_ms) + ' · 总耗时 ' + fmtMs(lat.total_ms)
      },
      {
        cls: 'ok',
        label: 'Prompt 缓存命中率',
        val: fmtPct(ref.cache_hit_rate),
        sub: 'Reasoning Tokens 总计 ' + (ref.total_reasoning_tokens || 0) + '（均值 ' + (ref.mean_reasoning_tokens != null ? ref.mean_reasoning_tokens : '—') + '）'
      },
      {
        cls: (fail.total_failures || 0) > 0 ? 'err' : 'ok',
        label: '异常与失败归因总数',
        val: String(fail.total_failures || 0),
        sub: '主归因：' + topFail
      }
    ];
    document.getElementById('kpiGrid').innerHTML = cards.map(function(c) {
      return '<div class="kpi-card ' + c.cls + '">' +
        '<div class="kpi-label">' + esc(c.label) + '</div>' +
        '<div class="kpi-value">' + esc(c.val) + '</div>' +
        '<div class="kpi-sub">' + esc(c.sub) + '</div></div>';
    }).join('');
  }

  // 初始化回合下拉菜单
  function populateTurnFilter() {
    const sel = document.getElementById('turnFilter');
    let htmlStr = '<option value="all">全部回合（共 ' + turns.length + ' 个）</option>';
    turns.forEach(function(t) {
      const label = '回合 #' + t.turn_index + '：' + (t.text || '(空)').slice(0, 26) + (t.text && t.text.length > 26 ? '…' : '');
      htmlStr += '<option value="' + t.turn_index + '">' + esc(label) + '</option>';
    });
    sel.innerHTML = htmlStr;
  }

  // 过滤时间轴
  function applyFilters(keepStepIndex) {
    const q = state.searchText.trim().toLowerCase();
    state.filtered = steps.filter(function(st) {
      if (state.turnFilter !== 'all' && String(st.turn_index) !== String(state.turnFilter)) return false;
      if (state.kindFilter === 'fast_action' && st.kind !== 'fast_action') return false;
      if (state.kindFilter === 'reflection' && st.kind !== 'reflection') return false;
      if (state.kindFilter === 'bash' && st.kind !== 'bash') return false;
      if (state.kindFilter === 'failed') {
        const isFail = st.status === 'error' || st.interrupted || (st.failure_categories && st.failure_categories.length > 0);
        if (!isFail) return false;
      }
      if (q) {
        const hay = [
          st.title, st.subtitle, st.raw_text, st.turn_goal, st.bash_command,
          st.bash_stdout, st.bash_stderr, st.reasoning_summary,
          (st.failure_categories || []).join(' '),
          (st.actions || []).map(function(a) { return a.raw + ' ' + (a.error || ''); }).join(' ')
        ].join(' ').toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });

    const scrubber = document.getElementById('scrubber');
    scrubber.min = 0;
    scrubber.max = Math.max(0, state.filtered.length - 1);

    if (keepStepIndex != null) {
      const found = state.filtered.findIndex(function(s) { return s.index === keepStepIndex; });
      state.currentPos = found >= 0 ? found : 0;
    } else if (state.currentPos >= state.filtered.length) {
      state.currentPos = Math.max(0, state.filtered.length - 1);
    }
    renderTimeline();
    renderCurrentStep();
  }

  function renderTimeline() {
    const list = document.getElementById('timelineList');
    document.getElementById('timelineCount').textContent = state.filtered.length + ' / ' + steps.length + ' 步';
    if (!state.filtered.length) {
      list.innerHTML = '<div class="empty-box">当前筛选条件下没有匹配的时间轴步骤。</div>';
      return;
    }
    list.innerHTML = state.filtered.map(function(st, pos) {
      const isActive = pos === state.currentPos;
      const latTxt = st.kind === 'fast_action' && st.ttft_ms != null
        ? ('TTFT ' + Math.round(st.ttft_ms) + 'ms')
        : (st.elapsed_ms != null && st.elapsed_ms > 0 ? fmtMs(st.elapsed_ms) : '');
      const errBadges = (st.failure_categories || []).map(function(c) {
        return '<span class="badge badge-err">' + esc(c) + '</span>';
      }).join(' ');
      return '<button type="button" class="tl-item kind-' + esc(st.kind) + ' status-' + esc(st.status) + (isActive ? ' active' : '') + '" data-pos="' + pos + '">' +
        '<div class="tl-row">' +
          '<span>#' + st.index + ' · T' + st.turn_index + ' · ' + esc(kindLabel(st.kind)) + '</span>' +
          '<span class="mono">+' + st.rel_time_s.toFixed(1) + 's ' + esc(latTxt) + '</span>' +
        '</div>' +
        '<div class="tl-title">' + esc(st.title) + '</div>' +
        (st.subtitle ? '<div class="tl-sub">' + esc(st.subtitle) + '</div>' : '') +
        (errBadges ? '<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:2px;">' + errBadges + '</div>' : '') +
      '</button>';
    }).join('');
    const activeEl = list.querySelector('.tl-item.active');
    if (activeEl) activeEl.scrollIntoView({ block: 'nearest' });
  }

  function resolveFrameForStep(st) {
    const candidates = [];
    if (st.before_frame && frames[st.before_frame]) {
      candidates.push({ id: 'before', label: '操作前截屏', frame: frames[st.before_frame] });
    }
    if (st.after_frame && frames[st.after_frame] && st.after_frame !== st.before_frame) {
      candidates.push({ id: 'after', label: '操作后截屏', frame: frames[st.after_frame] });
    }
    (st.extra_frames || []).forEach(function(k, idx) {
      if (frames[k] && k !== st.before_frame && k !== st.after_frame) {
        candidates.push({ id: 'extra:' + idx, label: '思考中 #' + (idx + 1), frame: frames[k] });
      }
    });
    if (!candidates.length) return { candidates: [], selected: null };
    let selected = null;
    if (state.frameView === 'auto') {
      // 快动作优先看“操作前”（落点对应操作前画面），用户输入优先看“initial（after）”
      if (st.kind === 'fast_action') {
        selected = candidates.find(function(c) { return c.id === 'before'; }) || candidates[0];
      } else {
        selected = candidates.find(function(c) { return c.id === 'after'; }) || candidates[0];
      }
    } else {
      selected = candidates.find(function(c) { return c.id === state.frameView; }) || candidates[0];
    }
    return { candidates: candidates, selected: selected };
  }

  function renderSvgOverlays(svgEl, st, frameObj) {
    const w = frameObj.width || 1280;
    const h = frameObj.height || 720;
    svgEl.setAttribute('viewBox', '0 0 ' + w + ' ' + h);
    if (!state.showOverlay || st.kind !== 'fast_action') {
      svgEl.innerHTML = '';
      return;
    }
    const overlays = (st.actions || []).filter(function(a) { return a.overlay != null; }).map(function(a) { return a.overlay; });
    if (!overlays.length) {
      svgEl.innerHTML = '';
      return;
    }
    const unit = Math.max(w, h) / 1000;
    const parts = [
      '<defs>' +
        '<marker id="arrowOk" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#38bdf8"/></marker>' +
        '<marker id="arrowErr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#fb7185"/></marker>' +
      '</defs>'
    ];

    overlays.forEach(function(ov, idx) {
      const ok = ov.ok !== false;
      const stroke = !ok ? '#fb7185' : (ov.verb === 'right_click' ? '#f59e0b' : (ov.verb === 'drag' ? '#38bdf8' : '#22d3ee'));
      const fillSoft = !ok ? 'rgba(251,113,133,0.22)' : 'rgba(34,211,238,0.18)';
      const rOuter = Math.max(14, 18 * unit);
      const rInner = Math.max(4, 5 * unit);
      const sw = Math.max(2, 2.6 * unit);
      const fontSize = Math.max(12, 13.5 * unit);

      function drawBubble(bx, by, text) {
        const padX = 8 * unit, boxH = fontSize + 10 * unit;
        const estW = Math.max(80 * unit, Math.min(360 * unit, text.length * fontSize * 0.62 + padX * 2));
        let tx = bx + rOuter + 6 * unit;
        let ty = by - boxH - 4 * unit;
        if (tx + estW > w - 8) tx = Math.max(8, bx - estW - rOuter - 6 * unit);
        if (ty < 8) ty = Math.min(h - boxH - 8, by + rOuter + 6 * unit);
        return '<g>' +
          '<rect x="' + tx.toFixed(1) + '" y="' + ty.toFixed(1) + '" width="' + estW.toFixed(1) + '" height="' + boxH.toFixed(1) + '" rx="' + (5 * unit).toFixed(1) + '" fill="rgba(11,16,27,0.88)" stroke="' + stroke + '" stroke-width="' + (1.4 * unit).toFixed(1) + '"/>' +
          '<text x="' + (tx + padX).toFixed(1) + '" y="' + (ty + fontSize + 2.5 * unit).toFixed(1) + '" fill="#f8fafc" font-size="' + fontSize.toFixed(1) + '" font-family="ui-monospace,Consolas,monospace" font-weight="600">' + esc(text) + '</text>' +
        '</g>';
      }

      if (ov.kind === 'point' && ov.x_pct != null && ov.y_pct != null) {
        const cx = (ov.x_pct / 100) * w;
        const cy = (ov.y_pct / 100) * h;
        const cross = rOuter * 1.45;
        parts.push('<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="' + (rOuter * 1.35).toFixed(1) + '" fill="' + fillSoft + '" stroke="' + stroke + '" stroke-width="' + (sw * 0.7).toFixed(1) + '" stroke-dasharray="' + (4 * unit).toFixed(1) + ' ' + (3 * unit).toFixed(1) + '"/>');
        parts.push('<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="' + rOuter.toFixed(1) + '" fill="none" stroke="' + stroke + '" stroke-width="' + sw.toFixed(1) + '"/>');
        if (ov.verb === 'double_click') {
          parts.push('<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="' + (rOuter * 0.6).toFixed(1) + '" fill="none" stroke="' + stroke + '" stroke-width="' + (sw * 0.85).toFixed(1) + '"/>');
        }
        parts.push('<line x1="' + (cx - cross).toFixed(1) + '" y1="' + cy.toFixed(1) + '" x2="' + (cx + cross).toFixed(1) + '" y2="' + cy.toFixed(1) + '" stroke="' + stroke + '" stroke-width="' + (sw * 0.75).toFixed(1) + '"/>');
        parts.push('<line x1="' + cx.toFixed(1) + '" y1="' + (cy - cross).toFixed(1) + '" x2="' + cx.toFixed(1) + '" y2="' + (cy + cross).toFixed(1) + '" stroke="' + stroke + '" stroke-width="' + (sw * 0.75).toFixed(1) + '"/>');
        parts.push('<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="' + rInner.toFixed(1) + '" fill="' + stroke + '" stroke="#0b101b" stroke-width="' + (1.5 * unit).toFixed(1) + '"/>');
        if (!ok) {
          const xsz = rOuter * 0.65;
          parts.push('<line x1="' + (cx - xsz).toFixed(1) + '" y1="' + (cy - xsz).toFixed(1) + '" x2="' + (cx + xsz).toFixed(1) + '" y2="' + (cy + xsz).toFixed(1) + '" stroke="#fff" stroke-width="' + sw.toFixed(1) + '"/>');
          parts.push('<line x1="' + (cx + xsz).toFixed(1) + '" y1="' + (cy - xsz).toFixed(1) + '" x2="' + (cx - xsz).toFixed(1) + '" y2="' + (cy + xsz).toFixed(1) + '" stroke="#fff" stroke-width="' + sw.toFixed(1) + '"/>');
        }
        const tag = (overlays.length > 1 ? '#' + (idx + 1) + ' ' : '') + ov.label + (ok ? '' : ' [失败]');
        parts.push(drawBubble(cx, cy, tag));
      } else if (ov.kind === 'drag' && ov.x_pct != null && ov.x2_pct != null) {
        const x1 = (ov.x_pct / 100) * w, y1 = (ov.y_pct / 100) * h;
        const x2 = (ov.x2_pct / 100) * w, y2 = (ov.y2_pct / 100) * h;
        parts.push('<line x1="' + x1.toFixed(1) + '" y1="' + y1.toFixed(1) + '" x2="' + x2.toFixed(1) + '" y2="' + y2.toFixed(1) + '" stroke="' + stroke + '" stroke-width="' + (sw * 1.15).toFixed(1) + '" stroke-dasharray="' + (8 * unit).toFixed(1) + ' ' + (5 * unit).toFixed(1) + '" marker-end="url(#' + (ok ? 'arrowOk' : 'arrowErr') + ')"/>');
        parts.push('<circle cx="' + x1.toFixed(1) + '" cy="' + y1.toFixed(1) + '" r="' + (rOuter * 0.65).toFixed(1) + '" fill="' + fillSoft + '" stroke="' + stroke + '" stroke-width="' + sw.toFixed(1) + '"/>');
        parts.push('<circle cx="' + x2.toFixed(1) + '" cy="' + y2.toFixed(1) + '" r="' + (rOuter * 0.65).toFixed(1) + '" fill="none" stroke="' + stroke + '" stroke-width="' + sw.toFixed(1) + '"/>');
        parts.push(drawBubble((x1 + x2) / 2, (y1 + y2) / 2, ov.label + (ok ? '' : ' [失败]')));
      } else if (ov.kind === 'polyline' && ov.points_pct && ov.points_pct.length >= 2) {
        const ptsStr = ov.points_pct.map(function(p) {
          return ((p[0] / 100) * w).toFixed(1) + ',' + ((p[1] / 100) * h).toFixed(1);
        }).join(' ');
        parts.push('<polyline points="' + ptsStr + '" fill="none" stroke="' + stroke + '" stroke-width="' + (sw * 1.2).toFixed(1) + '" stroke-linecap="round" stroke-linejoin="round"/>');
        const p0 = ov.points_pct[0];
        parts.push(drawBubble((p0[0] / 100) * w, (p0[1] / 100) * h, ov.label));
      } else if ((ov.kind === 'circle' || ov.kind === 'ellipse') && ov.x_pct != null) {
        const cx = (ov.x_pct / 100) * w, cy = (ov.y_pct / 100) * h;
        const rx = ((ov.rx_pct || 3) / 100) * w, ry = ((ov.ry_pct || 3) / 100) * h;
        parts.push('<ellipse cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" rx="' + rx.toFixed(1) + '" ry="' + ry.toFixed(1) + '" fill="' + fillSoft + '" stroke="' + stroke + '" stroke-width="' + sw.toFixed(1) + '" stroke-dasharray="' + (6 * unit).toFixed(1) + ' ' + (4 * unit).toFixed(1) + '"/>');
        parts.push(drawBubble(cx, cy, ov.label));
      }
    });
    svgEl.innerHTML = parts.join('');
  }

  function renderCurrentStep() {
    const scrubber = document.getElementById('scrubber');
    const counter = document.getElementById('stepCounter');
    const stageTabs = document.getElementById('frameTabs');
    const stageBox = document.getElementById('stageBox');
    const detailBody = document.getElementById('detailBody');

    if (!state.filtered.length) {
      counter.textContent = '0 / 0';
      scrubber.value = 0;
      stageTabs.innerHTML = '';
      stageBox.innerHTML = '<div class="empty-box">暂无可回放步骤</div>';
      detailBody.innerHTML = '<div class="empty-box">请选择步骤查看详情</div>';
      return;
    }

    const st = state.filtered[state.currentPos];
    scrubber.value = state.currentPos;
    counter.textContent = (state.currentPos + 1) + ' / ' + state.filtered.length + '（步骤 #' + st.index + ' · +' + st.rel_time_s.toFixed(1) + 's）';

    // 更新时间轴高亮
    document.querySelectorAll('#timelineList .tl-item').forEach(function(el, idx) {
      el.classList.toggle('active', idx === state.currentPos);
    });
    const activeItem = document.querySelector('#timelineList .tl-item.active');
    if (activeItem) activeItem.scrollIntoView({ block: 'nearest' });

    // 渲染截屏画布与操作前/后切换标签
    const resolved = resolveFrameForStep(st);
    stageTabs.innerHTML = resolved.candidates.map(function(c) {
      const active = resolved.selected && resolved.selected.id === c.id;
      return '<button type="button" class="btn btn-sm ' + (active ? 'active' : '') + '" data-frame-view="' + esc(c.id) + '">' + esc(c.label) + ' (#' + c.frame.seq + ')</button>';
    }).join('');

    if (resolved.selected && resolved.selected.frame.exists && resolved.selected.frame.src) {
      const fr = resolved.selected.frame;
      stageBox.innerHTML =
        '<div class="stage-canvas">' +
          '<img id="stageImg" src="' + esc(fr.src) + '" alt="截屏 #' + fr.seq + '" />' +
          '<svg id="stageSvg" preserveAspectRatio="none"></svg>' +
        '</div>' +
        '<div class="stage-meta">' +
          '<span class="badge badge-neutral">帧 seq=' + fr.seq + '</span>' +
          '<span class="badge badge-neutral">' + esc(fr.label) + '</span>' +
          '<span class="badge badge-neutral">' + fr.width + '×' + fr.height + '</span>' +
          '<span class="mono">' + esc(fr.ts_str || '') + '</span>' +
          '<span class="mono">' + esc(fr.file || '') + '</span>' +
        '</div>';
      renderSvgOverlays(document.getElementById('stageSvg'), st, fr);
    } else if (resolved.selected) {
      const fr = resolved.selected.frame;
      stageBox.innerHTML = '<div class="empty-box">截屏文件缺失或未嵌入：<code>' + esc(fr.file || '(无路径)') + '</code><br/>帧序号 seq=' + fr.seq + ' · ' + fr.width + '×' + fr.height + '</div>';
    } else {
      stageBox.innerHTML = '<div class="empty-box">当前步骤无关联截屏帧</div>';
    }

    // 渲染右侧详情
    const detailParts = [];
    const failTags = (st.failure_categories || []).map(function(c) {
      return '<span class="badge badge-err">' + esc(c) + '</span>';
    }).join(' ');
    detailParts.push(
      '<div class="detail-block">' +
        '<div class="detail-block-title"><span>步骤概览</span><span class="badge ' + kindBadgeClass(st.kind, st.status) + '">' + esc(kindLabel(st.kind)) + '</span></div>' +
        '<div style="font-size:14px;font-weight:700;margin-bottom:8px;word-break:break-word;">' + esc(st.title) + '</div>' +
        (failTags ? '<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px;">' + failTags + '</div>' : '') +
        '<div class="kv-grid">' +
          '<div class="kv-item"><span class="kv-k">时间轴序号</span><span class="kv-v mono">#' + st.index + '</span></div>' +
          '<div class="kv-item"><span class="kv-k">所属回合</span><span class="kv-v">回合 #' + st.turn_index + '</span></div>' +
          '<div class="kv-item"><span class="kv-k">时间戳</span><span class="kv-v mono">' + esc(st.ts_str || '—') + '</span></div>' +
          '<div class="kv-item"><span class="kv-k">相对耗时</span><span class="kv-v mono">+' + st.rel_time_s.toFixed(2) + 's</span></div>' +
          (st.ttft_ms != null ? '<div class="kv-item"><span class="kv-k">快路径 TTFT</span><span class="kv-v mono">' + fmtMs(st.ttft_ms) + '</span></div>' : '') +
          (st.elapsed_ms != null ? '<div class="kv-item"><span class="kv-k">执行/反思耗时</span><span class="kv-v mono">' + fmtMs(st.elapsed_ms) + '</span></div>' : '') +
        '</div>' +
        (st.turn_goal ? '<div style="margin-top:8px;font-size:12px;color:var(--text-muted);"><strong>当前回合目标：</strong>' + esc(st.turn_goal) + '</div>' : '') +
      '</div>'
    );

    if (st.kind === 'fast_action') {
      const actHtml = (st.actions || []).map(function(a, idx) {
        const refBadges = (a.refs || []).map(function(r) { return '<span class="badge badge-purple">@' + esc(r) + '</span>'; }).join(' ');
        const statusBadge = a.ok
          ? '<span class="badge badge-ok">成功</span>'
          : (a.is_stale_ref ? '<span class="badge badge-err">STALE_REF</span>' : '<span class="badge badge-err">失败</span>');
        const coordTxt = a.overlay
          ? (a.overlay.kind === 'drag'
            ? ('(' + Math.round(a.overlay.raw_x) + ',' + Math.round(a.overlay.raw_y) + ') → (' + Math.round(a.overlay.raw_x2) + ',' + Math.round(a.overlay.raw_y2) + ') [' + a.overlay.coord_space + ']')
            : (a.overlay.raw_x != null ? ('(' + Math.round(a.overlay.raw_x) + ', ' + Math.round(a.overlay.raw_y) + ') [' + a.overlay.coord_space + ']') : ''))
          : '';
        return '<div class="action-card ' + (a.ok ? '' : 'failed') + '">' +
          '<div class="action-head">' +
            '<div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center;">' +
              '<span class="badge badge-info">#' + (idx + 1) + ' ' + esc(a.verb) + '</span>' +
              refBadges + statusBadge +
              (a.simulated ? '<span class="badge badge-neutral">模拟执行</span>' : '') +
            '</div>' +
            '<span class="mono" style="font-size:11px;color:var(--text-muted);">' + fmtMs(a.elapsed_ms) + '</span>' +
          '</div>' +
          '<pre class="code-box">' + esc(a.raw) + '</pre>' +
          (coordTxt ? '<div style="font-size:11.5px;color:var(--text-muted);">坐标映射：<span class="mono">' + esc(coordTxt) + '</span>' + (a.args && a.args.ref_label ? ' · 控件：' + esc(a.args.ref_label) : '') + '</div>' : '') +
          (a.error ? '<div class="err-text">错误原因：' + esc(a.error) + '</div>' : '') +
        '</div>';
      }).join('');
      detailParts.push(
        '<div class="detail-block">' +
          '<div class="detail-block-title"><span>动作执行明细（' + (st.actions || []).length + ' 条）</span></div>' +
          (actHtml || '<div style="font-size:12px;color:var(--text-muted);">无执行动作记录（可能已被用户提前中断）</div>') +
        '</div>'
      );
      if (st.raw_text) {
        detailParts.push(
          '<details class="fold"><summary>查看原始模型指令文本</summary><div class="fold-inner"><pre class="code-box">' + esc(st.raw_text) + '</pre></div></details>'
        );
      }
    } else if (st.kind === 'reflection') {
      const dec = st.decision || {};
      detailParts.push(
        '<div class="detail-block">' +
          '<div class="detail-block-title"><span>慢路径反思决策</span>' +
            '<div style="display:flex;gap:5px;">' +
              '<span class="badge ' + (dec.task_completed ? 'badge-ok' : 'badge-neutral') + '">已完成=' + String(!!dec.task_completed) + '</span>' +
              '<span class="badge ' + (dec.should_continue ? 'badge-info' : 'badge-neutral') + '">继续执行=' + String(!!dec.should_continue) + '</span>' +
            '</div>' +
          '</div>' +
          '<div class="kv-grid" style="margin-bottom:8px;">' +
            '<div class="kv-item"><span class="kv-k">Reasoning Tokens</span><span class="kv-v mono">' + (st.reasoning_tokens != null ? st.reasoning_tokens : '—') + '</span></div>' +
            '<div class="kv-item"><span class="kv-k">Prompt 缓存命中</span><span class="kv-v mono">' + fmtPct(st.cache_hit_rate) + '</span></div>' +
            '<div class="kv-item"><span class="kv-k">Prompt Tokens</span><span class="kv-v mono">' + (st.prompt_tokens != null ? st.prompt_tokens : '—') + '</span></div>' +
            '<div class="kv-item"><span class="kv-k">Cached Tokens</span><span class="kv-v mono">' + (st.cached_tokens != null ? st.cached_tokens : '—') + '</span></div>' +
          '</div>' +
          (dec.next_action_plan ? '<div style="margin-bottom:8px;"><div style="font-size:11.5px;color:var(--text-muted);margin-bottom:4px;">下一步行动计划（next_action_plan）</div><pre class="code-box">' + esc(dec.next_action_plan) + '</pre></div>' : '') +
          (st.reasoning_summary ? '<div><div style="font-size:11.5px;color:var(--text-muted);margin-bottom:4px;">低思考推理摘要（low_think_summary）</div><pre class="code-box">' + esc(st.reasoning_summary) + '</pre></div>' : '') +
        '</div>'
      );
      detailParts.push(
        '<details class="fold"><summary>展开完整决策与 Token Usage JSON</summary><div class="fold-inner"><pre class="code-box">' +
        esc(JSON.stringify({ decision: dec, usage: st.usage || {} }, null, 2)) + '</pre></div></details>'
      );
    } else if (st.kind === 'bash') {
      const badge = st.bash_blocked
        ? '<span class="badge badge-err">安全策略拦截</span>'
        : (st.bash_exit_code === 0 ? '<span class="badge badge-ok">退出码 0</span>' : '<span class="badge badge-err">退出码 ' + st.bash_exit_code + '</span>');
      detailParts.push(
        '<div class="detail-block">' +
          '<div class="detail-block-title"><span>Bash / PowerShell 执行</span>' + badge + '</div>' +
          '<pre class="code-box">$ ' + esc(st.bash_command) + '</pre>' +
        '</div>'
      );
      if (st.bash_stdout) {
        detailParts.push('<details class="fold" open><summary>标准输出（stdout，' + st.bash_stdout.length + ' 字符）</summary><div class="fold-inner"><pre class="code-box">' + esc(st.bash_stdout) + '</pre></div></details>');
      }
      if (st.bash_stderr) {
        detailParts.push('<details class="fold" open><summary>标准错误（stderr，' + st.bash_stderr.length + ' 字符）</summary><div class="fold-inner"><pre class="code-box" style="color:var(--err);">' + esc(st.bash_stderr) + '</pre></div></details>');
      }
    } else if (st.kind === 'user_input') {
      detailParts.push(
        '<div class="detail-block">' +
          '<div class="detail-block-title"><span>用户输入原文</span><span class="badge badge-info">来源：' + esc(st.source || 'user') + '</span></div>' +
          '<pre class="code-box">' + esc(st.raw_text) + '</pre>' +
        '</div>'
      );
    } else {
      detailParts.push(
        '<div class="detail-block">' +
          '<div class="detail-block-title"><span>事件详细数据</span></div>' +
          '<pre class="code-box">' + esc(JSON.stringify(st.metadata || { text: st.raw_text }, null, 2)) + '</pre>' +
        '</div>'
      );
    }

    detailBody.innerHTML = detailParts.join('');
  }

  // 一键跳转到指定 step_index
  function jumpToStep(stepIndex) {
    stopPlayback();
    let pos = state.filtered.findIndex(function(s) { return s.index === stepIndex; });
    if (pos === -1) {
      // 若被当前筛选隐藏，则自动重置筛选再跳转
      state.turnFilter = 'all';
      state.kindFilter = 'all';
      state.searchText = '';
      document.getElementById('turnFilter').value = 'all';
      document.getElementById('searchInput').value = '';
      document.querySelectorAll('[data-kind-filter]').forEach(function(b) {
        b.classList.toggle('active', b.getAttribute('data-kind-filter') === 'all');
      });
      applyFilters(stepIndex);
    } else {
      state.currentPos = pos;
      state.frameView = 'auto';
      renderCurrentStep();
    }
    const ws = document.getElementById('replayWorkspace');
    if (ws) ws.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  window.__jumpToStep = jumpToStep;

  // 播放控制
  function stopPlayback() {
    state.playing = false;
    if (state.timerId) { clearInterval(state.timerId); state.timerId = null; }
    document.getElementById('playBtn').textContent = '▶ 播放';
  }
  function startPlayback() {
    if (!state.filtered.length) return;
    if (state.currentPos >= state.filtered.length - 1) state.currentPos = 0;
    state.playing = true;
    document.getElementById('playBtn').textContent = '⏸ 暂停';
    const intervalMs = Math.max(250, Math.round(1200 / state.speed));
    if (state.timerId) clearInterval(state.timerId);
    state.timerId = setInterval(function() {
      if (state.currentPos < state.filtered.length - 1) {
        state.currentPos += 1;
        state.frameView = 'auto';
        renderCurrentStep();
      } else {
        stopPlayback();
      }
    }, intervalMs);
  }

  // 渲染纯 SVG 反思耗时直方图与趋势图
  function renderReflectionCharts() {
    const ref = summary.reflection || {};
    const buckets = ref.buckets || [];
    const points = ref.points || [];
    const lat = ref.latency || {};

    document.getElementById('reflectStatsPills').innerHTML =
      '<span class="badge badge-purple">次数 ' + (lat.count || 0) + '</span>' +
      '<span class="badge badge-info">均值 ' + fmtMs(lat.mean_ms) + '</span>' +
      '<span class="badge badge-info">P50 ' + fmtMs(lat.p50_ms) + '</span>' +
      '<span class="badge badge-warn">P95 ' + fmtMs(lat.p95_ms) + '</span>' +
      '<span class="badge badge-neutral">最大 ' + fmtMs(lat.max_ms) + '</span>';

    const histBox = document.getElementById('reflectHistBox');
    const maxCnt = Math.max(1, ...buckets.map(function(b) { return b.count || 0; }));
    const W = 540, H = 190, padL = 36, padR = 16, padT = 22, padB = 34;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const barGap = 18;
    const barW = Math.max(28, (plotW - barGap * (buckets.length + 1)) / Math.max(1, buckets.length));
    let svg = '<svg class="chart-svg" viewBox="0 0 ' + W + ' ' + H + '">';
    for (let g = 0; g <= 3; g++) {
      const gy = padT + (plotH * g) / 3;
      svg += '<line x1="' + padL + '" y1="' + gy.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + gy.toFixed(1) + '" stroke="var(--border)" stroke-dasharray="3 3"/>';
    }
    buckets.forEach(function(b, i) {
      const cnt = b.count || 0;
      const bh = (cnt / maxCnt) * plotH;
      const x = padL + barGap + i * (barW + barGap);
      const y = padT + plotH - bh;
      const fill = i >= 3 ? '#fb7185' : (i === 2 ? '#fbbf24' : '#38bdf8');
      svg += '<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + Math.max(2, bh).toFixed(1) + '" rx="5" fill="' + fill + '" opacity="0.88"/>';
      svg += '<text x="' + (x + barW / 2).toFixed(1) + '" y="' + Math.max(13, y - 6).toFixed(1) + '" text-anchor="middle" fill="var(--text)" font-size="11" font-weight="600">' + cnt + (cnt > 0 ? ' (' + Math.round((b.ratio || 0) * 100) + '%)' : '') + '</text>';
      svg += '<text x="' + (x + barW / 2).toFixed(1) + '" y="' + (H - 12) + '" text-anchor="middle" fill="var(--text-muted)" font-size="11">' + esc(b.label) + '</text>';
    });
    svg += '</svg>';
    histBox.innerHTML = svg;

    // 逐次反思趋势图（点击柱子跳转到对应步骤）
    const trendBox = document.getElementById('reflectTrendBox');
    if (!points.length) {
      trendBox.innerHTML = '<div class="empty-box">本会话未触发慢路径反思事件。</div>';
      return;
    }
    const maxMs = Math.max(500, ...points.map(function(p) { return p.elapsed_ms || 0; }));
    const maxTok = Math.max(1, ...points.map(function(p) { return p.reasoning_tokens || 0; }));
    const TW = 540, TH = 195, tPadL = 42, tPadR = 16, tPadT = 22, tPadB = 34;
    const tPlotW = TW - tPadL - tPadR, tPlotH = TH - tPadT - tPadB;
    const stepW = tPlotW / points.length;
    const bw = Math.max(8, Math.min(34, stepW * 0.62));
    let tsvg = '<svg class="chart-svg" viewBox="0 0 ' + TW + ' ' + TH + '">';
    for (let g = 0; g <= 3; g++) {
      const gy = tPadT + (tPlotH * g) / 3;
      const vLbl = fmtMs(maxMs * (1 - g / 3));
      tsvg += '<line x1="' + tPadL + '" y1="' + gy.toFixed(1) + '" x2="' + (TW - tPadR) + '" y2="' + gy.toFixed(1) + '" stroke="var(--border)" stroke-dasharray="3 3"/>';
      tsvg += '<text x="' + (tPadL - 6) + '" y="' + (gy + 4).toFixed(1) + '" text-anchor="end" fill="var(--text-dim)" font-size="10">' + esc(vLbl) + '</text>';
    }
    const linePts = [];
    points.forEach(function(p, i) {
      const cx = tPadL + i * stepW + stepW / 2;
      const bh = ((p.elapsed_ms || 0) / maxMs) * tPlotH;
      const by = tPadT + tPlotH - bh;
      const fill = p.elapsed_ms >= 4000 ? '#fb7185' : (p.elapsed_ms >= 2000 ? '#fbbf24' : '#a78bfa');
      tsvg += '<g style="cursor:pointer;" onclick="window.__jumpToStep(' + p.step_index + ')">' +
        '<title>步骤 #' + p.step_index + ' · 耗时 ' + fmtMs(p.elapsed_ms) + ' · Reasoning Tokens ' + (p.reasoning_tokens != null ? p.reasoning_tokens : '—') + ' · 缓存命中 ' + fmtPct(p.cache_hit_rate) + '（点击跳转）</title>' +
        '<rect x="' + (cx - bw / 2).toFixed(1) + '" y="' + by.toFixed(1) + '" width="' + bw.toFixed(1) + '" height="' + Math.max(2, bh).toFixed(1) + '" rx="3" fill="' + fill + '" opacity="0.85"/>' +
      '</g>';
      if (p.reasoning_tokens != null) {
        const ty = tPadT + tPlotH - (p.reasoning_tokens / maxTok) * tPlotH;
        linePts.push([cx, ty, p]);
      }
      if (points.length <= 16 || i % Math.ceil(points.length / 12) === 0) {
        tsvg += '<text x="' + cx.toFixed(1) + '" y="' + (TH - 12) + '" text-anchor="middle" fill="var(--text-muted)" font-size="10">#' + p.step_index + '</text>';
      }
    });
    if (linePts.length >= 2) {
      tsvg += '<polyline fill="none" stroke="#34d399" stroke-width="2" points="' + linePts.map(function(pt) { return pt[0].toFixed(1) + ',' + pt[1].toFixed(1); }).join(' ') + '"/>';
    }
    linePts.forEach(function(pt) {
      tsvg += '<circle cx="' + pt[0].toFixed(1) + '" cy="' + pt[1].toFixed(1) + '" r="3.2" fill="#34d399" stroke="var(--bg-panel)" stroke-width="1.2" style="cursor:pointer;" onclick="window.__jumpToStep(' + pt[2].step_index + ')"/>';
    });
    tsvg += '</svg>';
    trendBox.innerHTML = tsvg + '<div style="font-size:11.5px;color:var(--text-muted);margin-top:4px;">柱状：反思耗时（ms） · 绿线：Reasoning Tokens（点击任意数据点可直达时间轴对应步骤）</div>';
  }

  // 渲染 UIA @eN 命中率与 STALE_REF 诊断区
  function renderUiaDiagnostics() {
    const uia = summary.uia_refs || {};
    function ringSvg(rate, color) {
      const pct = rate == null ? 0 : Math.max(0, Math.min(1, rate));
      const r = 24, c = 2 * Math.PI * r;
      const dash = (pct * c).toFixed(2);
      return '<svg width="62" height="62" viewBox="0 0 62 62">' +
        '<circle cx="31" cy="31" r="' + r + '" fill="none" stroke="var(--bg-subtle)" stroke-width="6"/>' +
        '<circle cx="31" cy="31" r="' + r + '" fill="none" stroke="' + color + '" stroke-width="6" stroke-linecap="round" stroke-dasharray="' + dash + ' ' + c.toFixed(2) + '" transform="rotate(-90 31 31)"/>' +
        '<text x="31" y="35" text-anchor="middle" fill="var(--text)" font-size="11" font-weight="700">' + (rate == null ? '—' : Math.round(pct * 100) + '%') + '</text>' +
      '</svg>';
    }

    document.getElementById('uiaRings').innerHTML =
      '<div class="ring-card">' + ringSvg(uia.ref_adoption_rate, '#38bdf8') +
        '<div><div style="font-size:12px;color:var(--text-muted);">@eN 采用率</div>' +
        '<div style="font-size:16px;font-weight:700;">' + fmtPct(uia.ref_adoption_rate) + '</div>' +
        '<div style="font-size:11.5px;color:var(--text-muted);">@eN ' + (uia.ref_action_total || 0) + ' / 交互动作 ' + (uia.pointer_action_total || 0) + '</div></div></div>' +
      '<div class="ring-card">' + ringSvg(uia.ref_hit_rate, '#34d399') +
        '<div><div style="font-size:12px;color:var(--text-muted);">@eN 执行命中率</div>' +
        '<div style="font-size:16px;font-weight:700;">' + fmtPct(uia.ref_hit_rate) + '</div>' +
        '<div style="font-size:11.5px;color:var(--text-muted);">成功 ' + (uia.ref_success_count || 0) + ' · 失败 ' + (uia.ref_failed_count || 0) + '</div></div></div>' +
      '<div class="ring-card">' + ringSvg(uia.stale_ref_rate_of_refs, '#fb7185') +
        '<div><div style="font-size:12px;color:var(--text-muted);">STALE_REF 失效率</div>' +
        '<div style="font-size:16px;font-weight:700;color:' + ((uia.stale_ref_count || 0) > 0 ? 'var(--err)' : 'var(--ok)') + ';">' + (uia.stale_ref_count || 0) + ' 次</div>' +
        '<div style="font-size:11.5px;color:var(--text-muted);">纯坐标回退：' + (uia.coord_only_action_total || 0) + ' 次</div></div></div>';

    const inc = uia.stale_ref_incidents || [];
    const staleBox = document.getElementById('staleRefTableBox');
    if (!inc.length) {
      staleBox.innerHTML = '<div class="empty-box" style="padding:18px;">本会话未发生 STALE_REF 引用失效事件。</div>';
    } else {
      staleBox.innerHTML = '<div class="table-scroll"><table class="data-table"><thead><tr><th>步骤</th><th>时间</th><th>引用</th><th>原始指令</th><th>错误信息</th><th>定位</th></tr></thead><tbody>' +
        inc.map(function(item) {
          return '<tr><td class="mono">#' + item.step_index + '</td><td class="mono">' + esc(item.ts_str) + '</td>' +
            '<td>' + (item.refs || []).map(function(r) { return '<span class="badge badge-purple">@' + esc(r) + '</span>'; }).join(' ') + '</td>' +
            '<td class="mono">' + esc(item.raw) + '</td><td style="color:var(--err);">' + esc(item.error) + '</td>' +
            '<td><button type="button" class="jump-btn" onclick="window.__jumpToStep(' + item.step_index + ')">跳转</button></td></tr>';
        }).join('') + '</tbody></table></div>';
    }
  }

  // 渲染失败归因分布与明细列表
  function renderFailurePanel() {
    const fail = summary.failures || {};
    const cats = fail.categories || [];
    const incs = fail.incidents || [];
    const barsEl = document.getElementById('failureBars');
    const filterEl = document.getElementById('failureCatFilter');
    const tblEl = document.getElementById('failureTableBox');

    if (!cats.length) {
      barsEl.innerHTML = '<div class="empty-box" style="padding:18px;">本会话所有步骤执行顺畅，无失败、安全拦截或任务中断记录。</div>';
      filterEl.innerHTML = '';
      tblEl.innerHTML = '';
      return;
    }

    const maxC = Math.max(1, ...cats.map(function(c) { return c.count; }));
    barsEl.innerHTML = cats.map(function(c) {
      const pct = Math.round((c.count / maxC) * 100);
      return '<div class="fail-bar-item">' +
        '<div class="fail-bar-head"><span><strong>' + esc(c.category) + '</strong></span><span class="mono">' + c.count + ' 次（' + fmtPct(c.ratio) + '）</span></div>' +
        '<div class="bar-track"><div class="bar-fill err" style="width:' + pct + '%"></div></div>' +
      '</div>';
    }).join('');

    const pillHtml = ['<button type="button" class="btn btn-sm ' + (state.failureCatFilter === 'all' ? 'active' : '') + '" data-fail-cat="all">全部 (' + incs.length + ')</button>']
      .concat(cats.map(function(c) {
        return '<button type="button" class="btn btn-sm ' + (state.failureCatFilter === c.category ? 'active' : '') + '" data-fail-cat="' + esc(c.category) + '">' + esc(c.category) + ' (' + c.count + ')</button>';
      })).join(' ');
    filterEl.innerHTML = pillHtml;

    const visibleIncs = state.failureCatFilter === 'all' ? incs : incs.filter(function(i) { return i.category === state.failureCatFilter; });
    tblEl.innerHTML = '<div class="table-scroll"><table class="data-table"><thead><tr><th>归因分类</th><th>步骤</th><th>时间</th><th>指令 / 事件</th><th>详情</th><th>定位</th></tr></thead><tbody>' +
      visibleIncs.map(function(item) {
        return '<tr><td><span class="badge badge-err">' + esc(item.category) + '</span></td>' +
          '<td class="mono">#' + item.step_index + ' (T' + item.turn_index + ')</td>' +
          '<td class="mono">' + esc(item.ts_str) + '</td>' +
          '<td class="mono">' + esc((item.command || '').slice(0, 64)) + '</td>' +
          '<td>' + esc((item.detail || '').slice(0, 140)) + '</td>' +
          '<td><button type="button" class="jump-btn" onclick="window.__jumpToStep(' + item.step_index + ')">定位</button></td></tr>';
      }).join('') + '</tbody></table></div>';
  }

  // 渲染动词分布与 TTFT 卡片
  function renderVerbAndTtft() {
    const verbs = summary.verb_counts || {};
    const entries = Object.entries(verbs);
    const ttft = summary.ttft || {};
    document.getElementById('ttftPills').innerHTML =
      '<span class="badge badge-info">样本 ' + (ttft.count || 0) + '</span>' +
      '<span class="badge badge-ok">均值 ' + fmtMs(ttft.mean_ms) + '</span>' +
      '<span class="badge badge-info">P50 ' + fmtMs(ttft.p50_ms) + '</span>' +
      '<span class="badge badge-warn">P95 ' + fmtMs(ttft.p95_ms) + '</span>' +
      '<span class="badge badge-neutral">最大 ' + fmtMs(ttft.max_ms) + '</span>';

    const box = document.getElementById('verbBars');
    if (!entries.length) {
      box.innerHTML = '<div class="empty-box" style="padding:18px;">暂无动作动词统计。</div>';
      return;
    }
    const maxV = Math.max(1, ...entries.map(function(e) { return e[1]; }));
    box.innerHTML = entries.map(function(e) {
      const pct = Math.round((e[1] / maxV) * 100);
      return '<div class="fail-bar-item">' +
        '<div class="fail-bar-head"><span class="mono">' + esc(e[0]) + '</span><span class="mono">' + e[1] + ' 次</span></div>' +
        '<div class="bar-track"><div class="bar-fill" style="width:' + pct + '%"></div></div>' +
      '</div>';
    }).join('');
  }

  // 绑定交互事件
  document.getElementById('timelineList').addEventListener('click', function(ev) {
    const btn = ev.target.closest('.tl-item');
    if (!btn) return;
    stopPlayback();
    state.currentPos = parseInt(btn.getAttribute('data-pos'), 10) || 0;
    state.frameView = 'auto';
    renderCurrentStep();
  });
  document.getElementById('frameTabs').addEventListener('click', function(ev) {
    const btn = ev.target.closest('[data-frame-view]');
    if (!btn) return;
    state.frameView = btn.getAttribute('data-frame-view');
    renderCurrentStep();
  });
  document.getElementById('overlayToggle').addEventListener('change', function(ev) {
    state.showOverlay = !!ev.target.checked;
    renderCurrentStep();
  });
  document.getElementById('prevBtn').addEventListener('click', function() {
    stopPlayback();
    if (state.currentPos > 0) { state.currentPos -= 1; state.frameView = 'auto'; renderCurrentStep(); }
  });
  document.getElementById('nextBtn').addEventListener('click', function() {
    stopPlayback();
    if (state.currentPos < state.filtered.length - 1) { state.currentPos += 1; state.frameView = 'auto'; renderCurrentStep(); }
  });
  document.getElementById('playBtn').addEventListener('click', function() {
    if (state.playing) stopPlayback(); else startPlayback();
  });
  document.getElementById('speedSel').addEventListener('change', function(ev) {
    state.speed = parseFloat(ev.target.value) || 1;
    if (state.playing) startPlayback();
  });
  document.getElementById('scrubber').addEventListener('input', function(ev) {
    stopPlayback();
    state.currentPos = parseInt(ev.target.value, 10) || 0;
    state.frameView = 'auto';
    renderCurrentStep();
  });
  document.getElementById('turnFilter').addEventListener('change', function(ev) {
    stopPlayback();
    state.turnFilter = ev.target.value;
    applyFilters(null);
  });
  document.querySelectorAll('[data-kind-filter]').forEach(function(btn) {
    btn.addEventListener('click', function() {
      stopPlayback();
      state.kindFilter = btn.getAttribute('data-kind-filter');
      document.querySelectorAll('[data-kind-filter]').forEach(function(b) {
        b.classList.toggle('active', b === btn);
      });
      applyFilters(null);
    });
  });
  document.getElementById('searchInput').addEventListener('input', function(ev) {
    stopPlayback();
    state.searchText = ev.target.value || '';
    applyFilters(null);
  });
  document.getElementById('failureCatFilter').addEventListener('click', function(ev) {
    const btn = ev.target.closest('[data-fail-cat]');
    if (!btn) return;
    state.failureCatFilter = btn.getAttribute('data-fail-cat');
    renderFailurePanel();
  });

  // 键盘快捷键：← / → 切步，Space 播放/暂停，B 切换操作前/操作后截屏
  document.addEventListener('keydown', function(ev) {
    const tag = (ev.target && ev.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
    if (ev.key === 'ArrowLeft') {
      ev.preventDefault();
      stopPlayback();
      if (state.currentPos > 0) { state.currentPos -= 1; state.frameView = 'auto'; renderCurrentStep(); }
    } else if (ev.key === 'ArrowRight') {
      ev.preventDefault();
      stopPlayback();
      if (state.currentPos < state.filtered.length - 1) { state.currentPos += 1; state.frameView = 'auto'; renderCurrentStep(); }
    } else if (ev.key === ' ' || ev.code === 'Space') {
      ev.preventDefault();
      if (state.playing) stopPlayback(); else startPlayback();
    } else if (ev.key === 'b' || ev.key === 'B') {
      state.frameView = (state.frameView === 'after') ? 'before' : 'after';
      renderCurrentStep();
    }
  });

  // 初次渲染
  renderWarnings();
  renderKPIs();
  populateTurnFilter();
  applyFilters(null);
  renderReflectionCharts();
  renderUiaDiagnostics();
  renderFailurePanel();
  renderVerbAndTtft();
})();
"""


def render_run_report_html(
    loaded: LoadedRun,
    *,
    embed_images: bool = True,
    max_image_width: int = 960,
    output_dir: Path | None = None,
) -> str:
    """渲染单个会话的零外部依赖自包含中文 HTML 诊断回放报告。"""
    payload = _build_run_payload(
        loaded,
        embed_images=embed_images,
        max_image_width=max_image_width,
        output_dir=output_dir,
    )
    summary = loaded.summary
    run_id_esc = html.escape(loaded.run_id)
    source_esc = html.escape(loaded.source_format)
    cs_esc = html.escape(loaded.coord_space_resolved)
    cs_reason_esc = html.escape(loaded.coord_space_reason)
    time_span = ""
    if summary and summary.started_at:
        time_span = f"{summary.started_at} ~ {summary.ended_at or summary.started_at}"
    time_span_esc = html.escape(time_span or "暂无时间戳")
    mode_tag = "图片内嵌单文件" if embed_images else "相对路径轻量模式"
    json_script = _safe_json_for_script(payload)

    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>SkyDuplex 会话诊断回放报告 · {run_id_esc}</title>
<style>
{_SHARED_THEME_CSS}
{_RUN_REPORT_CSS}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <div class="brand-logo">SD</div>
    <div>
      <div class="brand-title">SkyDuplex 离线诊断与评测回放 · <span class="mono">{run_id_esc}</span></div>
      <div class="brand-sub">
        <span>时间范围：{time_span_esc}</span>
        <span class="badge badge-info">数据源：{source_esc}</span>
        <span class="badge badge-purple" title="{cs_reason_esc}">坐标系：{cs_esc}</span>
        <span class="badge badge-neutral">{mode_tag}</span>
      </div>
    </div>
  </div>
  <div class="topbar-actions">
    <button type="button" class="btn" id="exportJsonBtn">⬇ 导出指标 JSON</button>
    <button type="button" class="btn" id="themeBtn">☀ 切换亮色</button>
  </div>
</header>

<main class="container">
  <div id="warningsBox" class="alert-banner" style="display:none;"></div>
  <section class="kpi-grid" id="kpiGrid"></section>

  <section class="panel" id="replayWorkspace" style="margin-bottom:16px;">
    <div class="controls-bar">
      <div class="playback-group">
        <button type="button" class="btn btn-primary btn-sm" id="playBtn">▶ 播放</button>
        <button type="button" class="btn btn-sm" id="prevBtn" title="上一步 (←)">◀ 上一步</button>
        <button type="button" class="btn btn-sm" id="nextBtn" title="下一步 (→)">下一步 ▶</button>
        <select id="speedSel" class="select-ctl" title="回放倍速">
          <option value="0.5">0.5x</option>
          <option value="1" selected>1x</option>
          <option value="2">2x</option>
          <option value="4">4x</option>
        </select>
      </div>
      <div class="scrubber-wrap">
        <input type="range" id="scrubber" min="0" max="0" value="0" />
        <span id="stepCounter" class="mono" style="font-size:12px;color:var(--text-muted);white-space:nowrap;">0 / 0</span>
      </div>
      <div style="font-size:11.5px;color:var(--text-dim);">
        快捷键：<span class="kbd">←</span>/<span class="kbd">→</span> 切步 · <span class="kbd">Space</span> 播放 · <span class="kbd">B</span> 前后帧
      </div>
    </div>

    <div class="controls-bar" style="border-top:none;padding-top:8px;padding-bottom:8px;">
      <div class="filter-group">
        <select id="turnFilter" class="select-ctl"></select>
        <button type="button" class="btn btn-sm active" data-kind-filter="all">全部</button>
        <button type="button" class="btn btn-sm" data-kind-filter="fast_action">动作</button>
        <button type="button" class="btn btn-sm" data-kind-filter="reflection">反思</button>
        <button type="button" class="btn btn-sm" data-kind-filter="bash">Bash</button>
        <button type="button" class="btn btn-sm" data-kind-filter="failed">仅看失败/中断</button>
      </div>
      <input type="search" id="searchInput" class="input-ctl" placeholder="检索指令、错误、反思计划或输出…" style="min-width:220px;flex:0 1 300px;" />
    </div>

    <div class="panel-body">
      <div class="workspace">
        <div class="panel">
          <div class="panel-head">
            <div class="panel-title">事件时间轴</div>
            <span id="timelineCount" class="badge badge-neutral">0 步</span>
          </div>
          <div class="timeline-list" id="timelineList"></div>
        </div>

        <div class="panel">
          <div class="stage-tabs">
            <div id="frameTabs" style="display:flex;flex-wrap:wrap;gap:6px;"></div>
            <label class="toggle-label">
              <input type="checkbox" id="overlayToggle" checked />
              <span>显示 SVG 落点/拖拽标注</span>
            </label>
          </div>
          <div class="stage-box" id="stageBox"></div>
        </div>

        <div class="panel detail-panel">
          <div class="panel-head">
            <div class="panel-title">步骤诊断详情</div>
            <span class="badge badge-neutral">同步联动</span>
          </div>
          <div class="detail-body" id="detailBody"></div>
        </div>
      </div>
    </div>
  </section>

  <section class="analytics-grid">
    <div class="panel">
      <div class="panel-head">
        <div class="panel-title">慢路径反思耗时分布（直方图）</div>
        <div id="reflectStatsPills" style="display:flex;flex-wrap:wrap;gap:5px;"></div>
      </div>
      <div class="panel-body">
        <div id="reflectHistBox"></div>
        <div style="margin-top:12px;border-top:1px solid var(--border);padding-top:12px;">
          <div style="font-size:12.5px;font-weight:700;margin-bottom:6px;">逐次反思耗时与 Reasoning Tokens 趋势</div>
          <div id="reflectTrendBox"></div>
        </div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <div class="panel-title">UIA @eN 元素引用命中率 &amp; STALE_REF 诊断</div>
        <span class="badge badge-purple">混合定位指标</span>
      </div>
      <div class="panel-body">
        <div class="ring-row" id="uiaRings"></div>
        <div style="font-size:12.5px;font-weight:700;margin-bottom:6px;">STALE_REF 引用失效明细</div>
        <div id="staleRefTableBox"></div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <div class="panel-title">失败归因汇总与定位清单</div>
        <div id="failureCatFilter" style="display:flex;flex-wrap:wrap;gap:5px;"></div>
      </div>
      <div class="panel-body">
        <div class="fail-bars" id="failureBars"></div>
        <div id="failureTableBox"></div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <div class="panel-title">快路径动作动词分布 &amp; TTFT 延迟</div>
        <div id="ttftPills" style="display:flex;flex-wrap:wrap;gap:5px;"></div>
      </div>
      <div class="panel-body">
        <div class="fail-bars" id="verbBars"></div>
        <div style="margin-top:12px;font-size:12px;color:var(--text-muted);border-top:1px solid var(--border);padding-top:10px;">
          坐标系识别说明：{cs_reason_esc}
        </div>
      </div>
    </div>
  </section>
</main>

<script>
window.__SKYDUPLEX_REPORT__ = {json_script};
</script>
<script>
{_RUN_REPORT_JS}
</script>
</body>
</html>
"""


_BATCH_INDEX_JS = r"""
(function() {
  const DATA = window.__SKYDUPLEX_BATCH__;
  const runs = DATA.runs || [];
  const state = { sortKey: 'started_at', sortDir: 'desc', onlyActive: false, onlyFailed: false, query: '' };

  function esc(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function fmtPct(v) { return (v == null || isNaN(v)) ? '—' : (v * 100).toFixed(1) + '%'; }
  function fmtMs(v) { return (v == null || isNaN(v)) ? '—' : (v >= 1000 ? (v / 1000).toFixed(2) + 's' : Math.round(v) + 'ms'); }
  function fmtSec(v) {
    if (v == null || isNaN(v)) return '—';
    if (v < 60) return v.toFixed(1) + 's';
    return Math.floor(v / 60) + 'm ' + (v % 60).toFixed(1) + 's';
  }

  const rootEl = document.documentElement;
  function applyTheme(t) {
    rootEl.setAttribute('data-theme', t);
    const btn = document.getElementById('themeBtn');
    if (btn) btn.textContent = t === 'dark' ? '☀ 切换亮色' : '☾ 切换暗色';
    try { localStorage.setItem('skyduplex_diag_theme', t); } catch (_) {}
  }
  let initTheme = 'dark';
  try {
    const saved = localStorage.getItem('skyduplex_diag_theme');
    if (saved === 'light' || saved === 'dark') initTheme = saved;
  } catch (_) {}
  applyTheme(initTheme);
  document.getElementById('themeBtn').addEventListener('click', function() {
    applyTheme(rootEl.getAttribute('data-theme') === 'dark' ? 'light' : 'dark');
  });

  function renderKPIs() {
    const s = DATA.summary || {};
    const rlat = s.reflection_latency || {};
    const cards = [
      { cls: '', label: '扫描会话总数', val: (s.total_runs || 0) + ' 个', sub: '活跃 ' + (s.active_runs || 0) + ' · 空会话 ' + (s.empty_runs || 0) },
      { cls: 'ok', label: '综合动作成功率', val: fmtPct(s.overall_action_success_rate), sub: '成功 ' + (s.total_actions_success || 0) + ' / 总计 ' + (s.total_actions || 0) + ' 动作' },
      { cls: (s.total_stale_refs || 0) > 0 ? 'err' : 'purple', label: '全局 @eN 命中 / 采用率', val: fmtPct(s.overall_ref_hit_rate) + ' / ' + fmtPct(s.overall_ref_adoption_rate), sub: '@eN ' + (s.total_ref_actions || 0) + ' / 交互 ' + (s.total_pointer_actions || 0) + ' · STALE_REF ' + (s.total_stale_refs || 0) },
      { cls: 'purple', label: '全局反思 P50 / P95', val: fmtMs(rlat.p50_ms) + ' / ' + fmtMs(rlat.p95_ms), sub: '共 ' + (s.total_reflections || 0) + ' 次 · 缓存命中 ' + fmtPct(s.overall_cache_hit_rate) },
      { cls: (s.total_failures || 0) > 0 ? 'err' : 'ok', label: '累计失败与中断', val: String(s.total_failures || 0), sub: '总回合 ' + (s.total_turns || 0) + ' · 总截屏 ' + (s.total_screenshots || 0) }
    ];
    document.getElementById('batchKpis').innerHTML = cards.map(function(c) {
      return '<div class="kpi-card ' + c.cls + '"><div class="kpi-label">' + esc(c.label) + '</div><div class="kpi-value">' + esc(c.val) + '</div><div class="kpi-sub">' + esc(c.sub) + '</div></div>';
    }).join('');
  }

  function renderBatchCharts() {
    const s = DATA.summary || {};
    // 1. 活跃会话步数与失败对比 SVG
    const activeRuns = runs.filter(function(r) { return r.step_count > 0; }).slice(0, 16);
    const cmpEl = document.getElementById('compareChartBox');
    if (!activeRuns.length) {
      cmpEl.innerHTML = '<div class="empty-box" style="padding:20px;">暂无含执行步骤的活跃会话。</div>';
    } else {
      const W = 560, H = 210, padL = 42, padR = 16, padT = 22, padB = 56;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const maxSteps = Math.max(1, ...activeRuns.map(function(r) { return r.step_count; }));
      const slotW = plotW / activeRuns.length;
      const bw = Math.max(10, Math.min(34, slotW * 0.58));
      let svg = '<svg class="chart-svg" viewBox="0 0 ' + W + ' ' + H + '">';
      activeRuns.forEach(function(r, i) {
        const cx = padL + i * slotW + slotW / 2;
        const bh = (r.step_count / maxSteps) * plotH;
        const by = padT + plotH - bh;
        const fill = r.failure_count > 0 ? '#fbbf24' : '#38bdf8';
        svg += '<a href="' + esc(r.report_href) + '"><title>' + esc(r.session_id) + '：' + r.step_count + ' 步，成功率 ' + fmtPct(r.action_success_rate) + '，失败 ' + r.failure_count + '</title>';
        svg += '<rect x="' + (cx - bw / 2).toFixed(1) + '" y="' + by.toFixed(1) + '" width="' + bw.toFixed(1) + '" height="' + Math.max(2, bh).toFixed(1) + '" rx="4" fill="' + fill + '" opacity="0.88"/>';
        svg += '<text x="' + cx.toFixed(1) + '" y="' + Math.max(13, by - 5).toFixed(1) + '" text-anchor="middle" fill="var(--text)" font-size="10.5" font-weight="600">' + r.step_count + '</text>';
        const shortId = r.session_id.length > 10 ? r.session_id.slice(-8) : r.session_id;
        svg += '<text x="' + cx.toFixed(1) + '" y="' + (H - 22) + '" text-anchor="middle" fill="var(--text-muted)" font-size="10" transform="rotate(-24 ' + cx.toFixed(1) + ' ' + (H - 22) + ')">' + esc(shortId) + '</text>';
        svg += '</a>';
      });
      svg += '</svg>';
      cmpEl.innerHTML = svg;
    }

    // 2. 跨会话失败归因汇总条形图
    const cats = s.failure_categories || [];
    const failEl = document.getElementById('batchFailureBars');
    if (!cats.length) {
      failEl.innerHTML = '<div class="empty-box" style="padding:20px;">所有会话均无失败、安全拦截或中断记录。</div>';
    } else {
      const maxC = Math.max(1, ...cats.map(function(c) { return c.count; }));
      failEl.innerHTML = cats.map(function(c) {
        const pct = Math.round((c.count / maxC) * 100);
        return '<div class="fail-bar-item"><div class="fail-bar-head"><span><strong>' + esc(c.category) + '</strong></span><span class="mono">' + c.count + ' 次（' + fmtPct(c.ratio) + '）</span></div>' +
          '<div class="bar-track"><div class="bar-fill err" style="width:' + pct + '%"></div></div></div>';
      }).join('');
    }
  }

  function renderTable() {
    const q = state.query.trim().toLowerCase();
    let rows = runs.filter(function(r) {
      if (state.onlyActive && r.step_count <= 0 && r.screenshot_count <= 0) return false;
      if (state.onlyFailed && r.failure_count <= 0) return false;
      if (q && (r.session_id.toLowerCase().indexOf(q) === -1) && ((r.top_failure || '').toLowerCase().indexOf(q) === -1)) return false;
      return true;
    });
    const dir = state.sortDir === 'asc' ? 1 : -1;
    rows.sort(function(a, b) {
      const av = a[state.sortKey], bv = b[state.sortKey];
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      if (typeof av === 'string') return av.localeCompare(bv) * dir;
      return (av - bv) * dir;
    });
    document.getElementById('batchCount').textContent = rows.length + ' / ' + runs.length + ' 会话';
    const tbody = document.getElementById('batchTableBody');
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="12" class="empty-box">没有符合筛选条件的会话。</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map(function(r) {
      const isEmpty = r.step_count === 0 && r.screenshot_count === 0;
      const statusBadge = isEmpty
        ? '<span class="badge badge-neutral">空会话</span>'
        : (r.failure_count > 0 ? '<span class="badge badge-err">含异常 (' + r.failure_count + ')</span>' : '<span class="badge badge-ok">正常</span>');
      return '<tr>' +
        '<td><a href="' + esc(r.report_href) + '" class="mono" style="font-weight:700;">' + esc(r.session_id) + '</a></td>' +
        '<td>' + statusBadge + '</td>' +
        '<td class="mono">' + esc(r.started_at || '—') + '</td>' +
        '<td class="mono">' + fmtSec(r.duration_s) + '</td>' +
        '<td class="mono">' + r.turn_count + ' / ' + r.step_count + '</td>' +
        '<td class="mono">' + r.action_total + ' (' + fmtPct(r.action_success_rate) + ')</td>' +
        '<td class="mono">' + fmtPct(r.ref_hit_rate) + ' / ' + fmtPct(r.ref_adoption_rate) + '</td>' +
        '<td class="mono" style="color:' + (r.stale_ref_count > 0 ? 'var(--err)' : 'inherit') + ';">' + r.stale_ref_count + '</td>' +
        '<td class="mono">' + r.reflection_count + ' (' + fmtMs(r.reflection_p95_ms) + ')</td>' +
        '<td class="mono">' + esc(r.coord_space) + '</td>' +
        '<td>' + (r.top_failure ? '<span class="badge badge-err">' + esc(r.top_failure) + '</span>' : '<span style="color:var(--text-dim);">—</span>') + '</td>' +
        '<td><a class="btn btn-sm btn-primary" href="' + esc(r.report_href) + '">打开回放</a></td>' +
      '</tr>';
    }).join('');
  }

  document.getElementById('batchSearch').addEventListener('input', function(ev) { state.query = ev.target.value || ''; renderTable(); });
  document.getElementById('onlyActiveChk').addEventListener('change', function(ev) { state.onlyActive = !!ev.target.checked; renderTable(); });
  document.getElementById('onlyFailedChk').addEventListener('change', function(ev) { state.onlyFailed = !!ev.target.checked; renderTable(); });
  document.getElementById('sortSelect').addEventListener('change', function(ev) {
    const parts = ev.target.value.split(':');
    state.sortKey = parts[0];
    state.sortDir = parts[1] || 'desc';
    renderTable();
  });

  renderKPIs();
  renderBatchCharts();
  renderTable();
})();
"""


def render_batch_index_html(
    batch: BatchDiagnosticsSummary,
    report_links: dict[str, str],
) -> str:
    """渲染批量扫描多会话的零外部依赖自包含中文 `index.html` 总览页。"""
    rows: list[dict[str, Any]] = []
    for s in batch.run_summaries:
        top_fail = s.failures.categories[0].category if s.failures.categories else ""
        rows.append(
            {
                "session_id": s.session_id,
                "source_format": s.source_format,
                "coord_space": s.coord_space,
                "started_at": s.started_at,
                "duration_s": s.duration_s,
                "turn_count": s.turn_count,
                "step_count": s.step_count,
                "screenshot_count": s.screenshot_count,
                "action_total": s.action_total,
                "action_success_rate": s.action_success_rate,
                "ref_adoption_rate": s.uia_refs.ref_adoption_rate,
                "ref_hit_rate": s.uia_refs.ref_hit_rate,
                "stale_ref_count": s.uia_refs.stale_ref_count,
                "reflection_count": s.reflection.latency.count,
                "reflection_p50_ms": s.reflection.latency.p50_ms,
                "reflection_p95_ms": s.reflection.latency.p95_ms,
                "failure_count": s.failures.total_failures,
                "top_failure": top_fail,
                "report_href": report_links.get(s.session_id, f"{s.session_id}.html"),
            }
        )

    payload = {
        "summary": {
            k: v for k, v in batch.to_dict().items() if k != "run_summaries"
        },
        "runs": rows,
    }
    json_script = _safe_json_for_script(payload)
    root_esc = html.escape(batch.runs_root)
    gen_esc = html.escape(batch.generated_at)

    return f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>SkyDuplex 批量会话诊断评测总览</title>
<style>
{_SHARED_THEME_CSS}
.batch-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin-bottom: 16px; }}
@media (max-width: 1024px) {{ .batch-grid {{ grid-template-columns: 1fr; }} }}
.batch-toolbar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }}
.chart-svg {{ width: 100%; height: auto; display: block; }}
.fail-bars {{ display: flex; flex-direction: column; gap: 10px; }}
.fail-bar-item {{ display: flex; flex-direction: column; gap: 4px; }}
.fail-bar-head {{ display: flex; justify-content: space-between; font-size: 12px; }}
.select-ctl, .input-ctl {{ background: var(--bg-subtle); border: 1px solid var(--border); border-radius: 8px; padding: 5px 10px; font-size: 12px; outline: none; }}
.toggle-label {{ display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--text-muted); cursor: pointer; }}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <div class="brand-logo">SD</div>
    <div>
      <div class="brand-title">SkyDuplex 批量会话诊断评测总览</div>
      <div class="brand-sub">
        <span>目录：<span class="mono">{root_esc}</span></span>
        <span class="badge badge-info">生成时间：{gen_esc}</span>
      </div>
    </div>
  </div>
  <div class="topbar-actions">
    <button type="button" class="btn" id="themeBtn">☀ 切换亮色</button>
  </div>
</header>

<main class="container">
  <section class="kpi-grid" id="batchKpis"></section>

  <section class="batch-grid">
    <div class="panel">
      <div class="panel-head">
        <div class="panel-title">活跃会话步数与异常分布对比</div>
        <span class="badge badge-neutral">点击柱子直达单会话回放</span>
      </div>
      <div class="panel-body" id="compareChartBox"></div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <div class="panel-title">跨会话失败归因聚合分布</div>
        <span class="badge badge-err">全局根因</span>
      </div>
      <div class="panel-body">
        <div class="fail-bars" id="batchFailureBars"></div>
      </div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <div class="panel-title">会话横向对比列表 <span id="batchCount" class="badge badge-neutral">0</span></div>
      <div class="batch-toolbar">
        <input type="search" id="batchSearch" class="input-ctl" placeholder="按会话 ID 或失败归因搜索…" />
        <select id="sortSelect" class="select-ctl">
          <option value="started_at:desc">按时间降序</option>
          <option value="step_count:desc">按总步数降序</option>
          <option value="failure_count:desc">按失败次数降序</option>
          <option value="stale_ref_count:desc">按 STALE_REF 降序</option>
          <option value="reflection_p95_ms:desc">按反思 P95 降序</option>
          <option value="action_success_rate:asc">按成功率升序</option>
        </select>
        <label class="toggle-label"><input type="checkbox" id="onlyActiveChk" /><span>仅看活跃会话</span></label>
        <label class="toggle-label"><input type="checkbox" id="onlyFailedChk" /><span>仅看含失败会话</span></label>
      </div>
    </div>
    <div style="overflow-x:auto;">
      <table class="data-table">
        <thead>
          <tr>
            <th>会话 ID</th>
            <th>状态</th>
            <th>开始时间</th>
            <th>总时长</th>
            <th>回合 / 步数</th>
            <th>动作数（成功率）</th>
            <th>@eN 命中 / 采用率</th>
            <th>STALE_REF</th>
            <th>反思次数（P95）</th>
            <th>坐标系</th>
            <th>主要归因</th>
            <th>报告</th>
          </tr>
        </thead>
        <tbody id="batchTableBody"></tbody>
      </table>
    </div>
  </section>
</main>

<script>
window.__SKYDUPLEX_BATCH__ = {json_script};
</script>
<script>
{_BATCH_INDEX_JS}
</script>
</body>
</html>
"""


def write_run_report(
    loaded: LoadedRun,
    output_path: str | Path,
    *,
    embed_images: bool = True,
    max_image_width: int = 960,
) -> Path:
    """将单个会话的诊断回放报告写入指定 HTML 文件。"""
    out = Path(output_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    html_text = render_run_report_html(
        loaded,
        embed_images=embed_images,
        max_image_width=max_image_width,
        output_dir=out.parent,
    )
    out.write_text(html_text, encoding="utf-8")
    return out


def write_batch_reports(
    runs: list[LoadedRun],
    batch: BatchDiagnosticsSummary,
    output_dir: str | Path,
    *,
    embed_images: bool = True,
    max_image_width: int = 960,
) -> tuple[Path, list[Path]]:
    """批量生成每个会话的独立 HTML 报告及汇总 `index.html`，返回 `(index_path, report_paths)`。"""
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    report_links: dict[str, str] = {}
    generated_files: list[Path] = []
    for run in runs:
        fname = f"{run.run_id}.html"
        fpath = write_run_report(
            run,
            out_dir / fname,
            embed_images=embed_images,
            max_image_width=max_image_width,
        )
        report_links[run.run_id] = fname
        generated_files.append(fpath)

    index_html = render_batch_index_html(batch, report_links)
    index_path = out_dir / "index.html"
    index_path.write_text(index_html, encoding="utf-8")
    return index_path, generated_files
