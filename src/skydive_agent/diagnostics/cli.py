"""SkyDuplex `runs/` 离线可视化诊断与评测回放 CLI 工具。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .benchmark import (
    compare_run_dirs,
    format_benchmark_report_text,
    run_cua_benchmark,
    write_benchmark_html,
)
from .html_report import write_batch_reports, write_run_report
from .loader import discover_run_dirs, load_run
from .metrics import compute_batch_summary
from .models import BatchDiagnosticsSummary, LoadedRun, RunDiagnosticsSummary


def _fmt_pct(val: float | None) -> str:
    return "—" if val is None else f"{val * 100:.1f}%"


def _fmt_ms(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{val / 1000:.2f}s" if val >= 1000.0 else f"{val:.1f}ms"


def _fmt_sec(val: float) -> str:
    if val < 60.0:
        return f"{val:.1f}s"
    mins = int(val // 60)
    secs = val - mins * 60
    return f"{mins}m {secs:.1f}s"


def format_run_summary_text(summary: RunDiagnosticsSummary) -> str:
    """将单会话诊断指标格式化为可读性强的中文终端汇总文本。"""
    uia = summary.uia_refs
    ref = summary.reflection
    lat = ref.latency
    ttft = summary.ttft
    fail = summary.failures

    lines = [
        f"=== SkyDuplex 会话诊断摘要：{summary.session_id} ===",
        f"目录路径   : {summary.run_dir}",
        f"数据来源   : {summary.source_format} | 坐标系: {summary.coord_space}（{summary.coord_space_reason}）",
        f"起止时间   : {summary.started_at or '—'} ~ {summary.ended_at or '—'} | 总时长: {_fmt_sec(summary.duration_s)}",
        f"规模统计   : {summary.turn_count} 回合 | {summary.step_count} 步骤 | {summary.screenshot_count} 截屏帧"
        + (f"（缺失 {summary.missing_frame_count} 帧）" if summary.missing_frame_count else ""),
        f"动作执行   : 总计 {summary.action_total} | 成功 {summary.action_success} | 失败 {summary.action_failed} | 成功率 {_fmt_pct(summary.action_success_rate)}",
        f"Fast TTFT  : 样本 {ttft.count} | 均值 {_fmt_ms(ttft.mean_ms)} | P50 {_fmt_ms(ttft.p50_ms)} | P95 {_fmt_ms(ttft.p95_ms)} | 最大 {_fmt_ms(ttft.max_ms)}",
        f"UIA @eN    : 交互动作 {uia.pointer_action_total} | @eN {uia.ref_action_total}（采用率 {_fmt_pct(uia.ref_adoption_rate)}）| 纯坐标 {uia.coord_only_action_total} | @eN 命中率 {_fmt_pct(uia.ref_hit_rate)} | STALE_REF {uia.stale_ref_count} 次",
        f"慢路径反思 : 共 {lat.count} 次 | 总耗时 {_fmt_ms(lat.total_ms)} | 均值 {_fmt_ms(lat.mean_ms)} | P50 {_fmt_ms(lat.p50_ms)} | P95 {_fmt_ms(lat.p95_ms)} | 最大 {_fmt_ms(lat.max_ms)}",
        f"Token 效率 : Reasoning Tokens 总计 {ref.total_reasoning_tokens}（均值 {ref.mean_reasoning_tokens if ref.mean_reasoning_tokens is not None else '—'}）| Prompt 缓存命中率 {_fmt_pct(ref.cache_hit_rate)}",
        f"Bash/记忆  : Bash {summary.bash_count} 次（失败 {summary.bash_failed_count} / 拦截 {summary.bash_blocked_count}）| 回忆 {summary.recall_count} 次 | 淘汰 {summary.eviction_count} 次 | 中断 {summary.interrupted_count} 次",
    ]
    if summary.ops_group_count or summary.screenshot_omitted_steps:
        lines.append(
            f"提速优化   : ops_group {summary.ops_group_count} 组（含 {summary.ops_group_substeps} 子步）| "
            f"screenshot=auto/off 省截屏 {summary.screenshot_omitted_steps} 步"
        )
    if ref.buckets and lat.count > 0:
        b_str = " | ".join(f"{b.label}:{b.count}" for b in ref.buckets)
        lines.append(f"反思分桶   : {b_str}")
    if fail.categories:
        f_str = " ; ".join(f"{c.category}={c.count}({_fmt_pct(c.ratio)})" for c in fail.categories)
        lines.append(f"失败归因   : 共 {fail.total_failures} 项 -> {f_str}")
    else:
        lines.append("失败归因   : 无失败、安全拦截或任务中断")
    if summary.corrupt_line_count:
        lines.append(f"解析容错   : 跳过 {summary.corrupt_line_count} 行损坏记录")
    return "\n".join(lines)


def format_batch_summary_text(batch: BatchDiagnosticsSummary) -> str:
    """将多会话批量诊断指标格式化为中文终端表格摘要。"""
    rlat = batch.reflection_latency
    lines = [
        f"=== SkyDuplex 批量会话诊断总览：{batch.runs_root} ===",
        f"会话数量   : 共 {batch.total_runs} 个（活跃 {batch.active_runs} / 空会话 {batch.empty_runs}）",
        f"总体规模   : {batch.total_turns} 回合 | {batch.total_steps} 步骤 | {batch.total_actions} 动作（综合成功率 {_fmt_pct(batch.overall_action_success_rate)}）| {batch.total_screenshots} 截屏",
        f"UIA @eN    : @eN {batch.total_ref_actions}/{batch.total_pointer_actions}（采用率 {_fmt_pct(batch.overall_ref_adoption_rate)}）| 命中率 {_fmt_pct(batch.overall_ref_hit_rate)} | STALE_REF {batch.total_stale_refs} 次",
        f"全局反思   : {batch.total_reflections} 次 | P50 {_fmt_ms(rlat.p50_ms)} | P95 {_fmt_ms(rlat.p95_ms)} | 缓存命中率 {_fmt_pct(batch.overall_cache_hit_rate)}",
    ]
    if batch.failure_categories:
        f_str = " ; ".join(f"{c.category}={c.count}" for c in batch.failure_categories)
        lines.append(f"失败归因   : 共 {batch.total_failures} 项 -> {f_str}")
    else:
        lines.append("失败归因   : 无失败记录")

    lines.append("")
    header = f"{'会话 ID':20s} {'步数':>5s} {'动作':>5s} {'成功率':>7s} {'@eN命中':>8s} {'STALE':>5s} {'反思P95':>8s} {'失败':>4s} {'坐标系':>6s}"
    lines.append(header)
    lines.append("-" * len(header))
    for s in batch.run_summaries:
        lines.append(
            f"{s.session_id:20s} {s.step_count:5d} {s.action_total:5d} "
            f"{_fmt_pct(s.action_success_rate):>7s} {_fmt_pct(s.uia_refs.ref_hit_rate):>8s} "
            f"{s.uia_refs.stale_ref_count:5d} {_fmt_ms(s.reflection.latency.p95_ms):>8s} "
            f"{s.failures.total_failures:4d} {s.coord_space:>6s}"
        )
    return "\n".join(lines)


def _add_report_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "target",
        help="单个会话目录（如 runs/sc_d7840066b8dc48）或包含多个会话的 runs 根目录",
    )
    p.add_argument(
        "-o",
        "--output",
        default=None,
        help="输出路径：单会话时为 HTML 文件路径（或目录）；批量模式时为输出目录",
    )
    p.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="可选：将结构化诊断评测指标导出为 JSON 文件",
    )
    embed_group = p.add_mutually_exclusive_group()
    embed_group.add_argument(
        "--embed-images",
        dest="embed_images",
        action="store_true",
        default=True,
        help="将截屏以 Base64 内嵌为完全自包含单文件 HTML（默认开启）",
    )
    embed_group.add_argument(
        "--no-embed-images",
        dest="embed_images",
        action="store_false",
        help="以相对路径引用帧图片，适合超大 run 快速轻量生成",
    )
    p.add_argument(
        "--max-image-width",
        type=int,
        default=960,
        help="内嵌图片时等比压缩的最大宽度（像素，默认 960；传 0 表示保持原尺寸）",
    )
    p.add_argument(
        "--coord-space",
        choices=["auto", "pixel", "1000"],
        default="auto",
        help="落点标注坐标空间：auto（自动识别，默认）、pixel（原生像素）或 1000（0..1000 归一化）",
    )
    p.add_argument(
        "--all",
        dest="batch_all",
        action="store_true",
        help="强制以批量汇总模式扫描目录下所有会话并生成各会话报告与 index.html",
    )
    p.add_argument(
        "--summary-only",
        action="store_true",
        help="仅在终端打印中文诊断评测摘要，不生成 HTML 报告",
    )


def build_parser() -> argparse.ArgumentParser:
    """构建支持 `report <path>` 及直接传 `<path>` 便捷用法的参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="python -m skydive_agent.diagnostics",
        description="SkyDuplex runs/ 离线可视化诊断与评测回放工具",
    )
    sub = parser.add_subparsers(dest="subcommand")
    rep = sub.add_parser(
        "report",
        help="解析会话日志并生成离线自包含 HTML 诊断回放报告或终端摘要",
    )
    _add_report_arguments(rep)

    bench = sub.add_parser(
        "benchmark",
        help="运行离线 CUA A/B 回归基准（baseline vs optimized），或对比两个 runs/ 目录",
    )
    bench.add_argument(
        "--compare",
        nargs=2,
        metavar=("RUN_A", "RUN_B"),
        default=None,
        help="直接对两个真实 runs/ 目录做 A/B 指标对比",
    )
    bench.add_argument("-o", "--output", default=None, help="可选：输出自包含 HTML 基准对比报告路径")
    bench.add_argument("--json", dest="json_path", default=None, help="可选：导出 JSON 基准报告路径")
    return parser


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """兼容直接传递路径（如 `python -m skydive_agent.diagnostics runs/sc_xxx`）与显式子命令。"""
    args_list = list(argv)
    if not args_list:
        return args_list
    if args_list[0] in ("-h", "--help", "report", "benchmark"):
        return args_list
    return ["report", *args_list]


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口函数，返回标准退出码（0 表示成功）。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not raw_argv:
        parser.print_help()
        return 2

    args = parser.parse_args(_normalize_argv(raw_argv))
    if args.subcommand == "benchmark":
        if args.compare:
            diff = compare_run_dirs(args.compare[0], args.compare[1])
            print(json.dumps(diff, ensure_ascii=False, indent=2))
            if args.json_path:
                jp = Path(args.json_path).expanduser().resolve()
                jp.parent.mkdir(parents=True, exist_ok=True)
                jp.write_text(json.dumps(diff, ensure_ascii=False, indent=2), encoding="utf-8")
            return 0
        report = run_cua_benchmark()
        print(format_benchmark_report_text(report))
        if args.json_path:
            jp = Path(args.json_path).expanduser().resolve()
            jp.parent.mkdir(parents=True, exist_ok=True)
            jp.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        if args.output:
            out_p = write_benchmark_html(report, args.output)
            print(f"\n[已生成基准 HTML 报告] {out_p}")
        return 0

    if args.subcommand != "report":
        parser.print_help()
        return 2

    try:
        is_batch_detected, run_dirs = discover_run_dirs(args.target)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    target_path = Path(args.target).expanduser().resolve()
    batch_mode = bool(args.batch_all or is_batch_detected)

    if batch_mode:
        if not run_dirs:
            print(f"[错误] 目录中未发现任何 SkyDuplex 会话目录：{target_path}", file=sys.stderr)
            return 1
        loaded_runs: list[LoadedRun] = [
            load_run(d, coord_space=args.coord_space) for d in run_dirs
        ]
        batch_summary = compute_batch_summary(str(target_path), loaded_runs)
        print(format_batch_summary_text(batch_summary))

        if args.json_path:
            jp = Path(args.json_path).expanduser().resolve()
            jp.parent.mkdir(parents=True, exist_ok=True)
            jp.write_text(
                json.dumps(batch_summary.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"\n[已导出 JSON 指标] {jp}")

        if not args.summary_only:
            out_dir = (
                Path(args.output).expanduser().resolve()
                if args.output
                else (Path.cwd() / f"{target_path.name}_diagnostics_report").resolve()
            )
            index_path, files = write_batch_reports(
                loaded_runs,
                batch_summary,
                out_dir,
                embed_images=args.embed_images,
                max_image_width=max(0, int(args.max_image_width)),
            )
            print(f"\n[已生成批量诊断报告] 共 {len(files)} 份会话报告，总览入口：{index_path}")
        return 0

    # 单会话模式
    run_dir = run_dirs[0]
    loaded = load_run(run_dir, coord_space=args.coord_space)
    assert loaded.summary is not None
    print(format_run_summary_text(loaded.summary))

    if args.json_path:
        jp = Path(args.json_path).expanduser().resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(
            json.dumps(loaded.summary.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n[已导出 JSON 指标] {jp}")

    if not args.summary_only:
        if args.output:
            out_p = Path(args.output).expanduser().resolve()
            if out_p.exists() and out_p.is_dir():
                out_p = out_p / f"{loaded.run_id}_report.html"
        else:
            out_p = (Path.cwd() / f"{loaded.run_id}_report.html").resolve()
        report_file = write_run_report(
            loaded,
            out_p,
            embed_images=args.embed_images,
            max_image_width=max(0, int(args.max_image_width)),
        )
        print(f"\n[已生成离线诊断报告] {report_file}")

    return 0
