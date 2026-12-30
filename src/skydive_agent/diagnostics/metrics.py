"""SkyDuplex 会话离线诊断评测指标引擎（UIA @eN 命中率、STALE_REF、反思耗时、失败归因与批量聚合）。"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import datetime
from typing import Iterable

from .models import (
    FAILURE_BASH_ERROR,
    FAILURE_CATEGORY_ORDER,
    FAILURE_EXECUTOR_ERROR,
    FAILURE_INTERRUPTED,
    FAILURE_LOOP_WARNING,
    FAILURE_OTHER,
    FAILURE_SAFETY_BLOCKED,
    FAILURE_STALE_REF,
    FAILURE_UIPI,
    BatchDiagnosticsSummary,
    FailureCategorySummary,
    FailureIncident,
    FailureMetrics,
    HistogramBucket,
    LatencyStats,
    LoadedRun,
    ReflectionMetrics,
    ReflectionPoint,
    RunDiagnosticsSummary,
    StaleRefIncident,
    TimelineStep,
    UiaRefMetrics,
)

# 反思耗时分桶定义（单位：毫秒）
REFLECTION_BUCKET_SPECS: tuple[tuple[str, float, float | None], ...] = (
    ("<1s", 0.0, 1000.0),
    ("1-2s", 1000.0, 2000.0),
    ("2-4s", 2000.0, 4000.0),
    ("4-8s", 4000.0, 8000.0),
    (">=8s", 8000.0, None),
)

_UIPI_RE = re.compile(
    r"uipi|high/admin|uiaccess=0|用户帐户控制|特权隔离|higher than miniskydive|higher-integrity",
    re.IGNORECASE,
)
_STALE_REF_RE = re.compile(
    r"stale_ref|not in the current ui snapshot",
    re.IGNORECASE,
)
_SAFETY_RE = re.compile(
    r"blocked by safety|safety guardrail|safety_confirm|security policy|安全策略|安全拦截|拒绝执行|forbidden command",
    re.IGNORECASE,
)
_LOOP_RE = re.compile(
    r"repeating loop|loop detected|entered a \d+-step repeating|consecutive steps without acting|死循环|循环告警",
    re.IGNORECASE,
)
_INTERRUPT_RE = re.compile(
    r"interrupted by user|cancelled by user|canceled by user|任务中断|用户中断",
    re.IGNORECASE,
)


def compute_percentile(sorted_values: list[float], p: float) -> float | None:
    """使用线性插值法计算有序样本的第 `p` 百分位数（`0 <= p <= 100`）。"""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    rank = (p / 100.0) * (len(sorted_values) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(sorted_values[lo], 2)
    frac = rank - lo
    val = sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac
    return round(val, 2)


def compute_latency_stats(values: Iterable[float]) -> LatencyStats:
    """计算延迟样本的计数、总和、均值、P50、P95、最小值和最大值。"""
    cleaned = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)) and float(v) >= 0.0)
    if not cleaned:
        return LatencyStats()
    total = sum(cleaned)
    return LatencyStats(
        count=len(cleaned),
        total_ms=round(total, 2),
        mean_ms=round(total / len(cleaned), 2),
        p50_ms=compute_percentile(cleaned, 50.0),
        p95_ms=compute_percentile(cleaned, 95.0),
        min_ms=round(cleaned[0], 2),
        max_ms=round(cleaned[-1], 2),
    )


def build_reflection_buckets(elapsed_values: list[float]) -> list[HistogramBucket]:
    """将反思耗时（毫秒）分桶生成直方图数据。"""
    total = len(elapsed_values)
    counts = [0 for _ in REFLECTION_BUCKET_SPECS]
    for ms in elapsed_values:
        for idx, (_label, low, high) in enumerate(REFLECTION_BUCKET_SPECS):
            if high is None:
                if ms >= low:
                    counts[idx] += 1
                    break
            elif low <= ms < high:
                counts[idx] += 1
                break
    buckets: list[HistogramBucket] = []
    for (label, low, high), cnt in zip(REFLECTION_BUCKET_SPECS, counts):
        buckets.append(
            HistogramBucket(
                label=label,
                min_ms=low,
                max_ms=high,
                count=cnt,
                ratio=round(cnt / total, 4) if total > 0 else 0.0,
            )
        )
    return buckets


def classify_action_error(error: str | None) -> str:
    """将单条动作的失败原因归类为标准中文失败归因标签。"""
    msg = (error or "").strip()
    if not msg:
        return FAILURE_EXECUTOR_ERROR
    if _STALE_REF_RE.search(msg):
        return FAILURE_STALE_REF
    if _UIPI_RE.search(msg):
        return FAILURE_UIPI
    if _SAFETY_RE.search(msg):
        return FAILURE_SAFETY_BLOCKED
    if _INTERRUPT_RE.search(msg):
        return FAILURE_INTERRUPTED
    if _LOOP_RE.search(msg):
        return FAILURE_LOOP_WARNING
    return FAILURE_EXECUTOR_ERROR


def _detect_loop_step_indices(steps: list[TimelineStep]) -> dict[int, str]:
    """检测同一回合内连续重复 3 次及以上相同交互动作（或显式循环告警文案）的步骤。"""
    flagged: dict[int, str] = {}
    recent_sigs: list[tuple[int, str]] = []
    last_turn = -1

    for st in steps:
        if st.turn_index != last_turn:
            recent_sigs.clear()
            last_turn = st.turn_index

        # 显式循环告警文本（如 reflection 计划或系统事件中的 loop warning）
        text_probe = " ".join(
            part
            for part in (
                st.raw_text,
                st.reasoning_summary,
                str((st.decision or {}).get("next_action_plan") or ""),
            )
            if part
        )
        if _LOOP_RE.search(text_probe):
            flagged[st.index] = "日志/反思中检测到循环或停滞告警"
            continue

        if st.kind != "fast_action" or not st.actions:
            continue

        # 跳过纯 wait/say/done/noop 等非重复循环判定动作
        sig_parts = []
        for a in st.actions:
            if a.verb in ("wait", "say", "done", "noop", "escalate"):
                continue
            sig_parts.append(f"{a.verb}:{a.raw.strip().lower()}:{'ok' if a.ok else 'err'}")
        if not sig_parts:
            continue

        sig = "|".join(sig_parts)
        recent_sigs.append((st.index, sig))
        if len(recent_sigs) >= 3 and recent_sigs[-1][1] == recent_sigs[-2][1] == recent_sigs[-3][1]:
            # 只在第 3 次连续完全相同时告警（避免 2 次正常 ESC/重试误报）
            if len(recent_sigs) == 3 or recent_sigs[-4][1] != sig:
                flagged[st.index] = f"连续 3 步重复执行相同动作：{st.actions[0].raw}"
    return flagged


def _aggregate_failures(incidents: list[FailureIncident]) -> FailureMetrics:
    total = len(incidents)
    by_cat: dict[str, list[int]] = defaultdict(list)
    counts: Counter[str] = Counter()
    for inc in incidents:
        counts[inc.category] += 1
        if inc.step_index not in by_cat[inc.category]:
            by_cat[inc.category].append(inc.step_index)

    ordered_cats: list[str] = [c for c in FAILURE_CATEGORY_ORDER if counts.get(c, 0) > 0]
    for c in counts:
        if c not in ordered_cats:
            ordered_cats.append(c)
    ordered_cats.sort(key=lambda c: (-counts[c], FAILURE_CATEGORY_ORDER.index(c) if c in FAILURE_CATEGORY_ORDER else 999))

    cat_summaries = [
        FailureCategorySummary(
            category=cat,
            count=counts[cat],
            ratio=round(counts[cat] / total, 4) if total > 0 else 0.0,
            step_indices=by_cat[cat],
        )
        for cat in ordered_cats
    ]
    return FailureMetrics(total_failures=total, categories=cat_summaries, incidents=incidents)


def compute_run_summary(loaded: LoadedRun, *, fallback_started_at: str = "") -> RunDiagnosticsSummary:
    """基于已解析的 `LoadedRun` 计算完整诊断评测指标，并把失败归因标签回写到对应时间轴步骤。"""
    steps = loaded.steps
    frames = loaded.frames

    # 起止时间与总时长
    ts_candidates = [s.ts for s in steps if s.ts > 0] + [f.ts for f in frames if f.ts > 0]
    ts_str_candidates = [(s.ts, s.ts_str) for s in steps if s.ts_str] + [(f.ts, f.ts_str) for f in frames if f.ts_str]
    started_at = fallback_started_at
    ended_at = fallback_started_at
    duration_s = 0.0
    if ts_str_candidates:
        ts_str_candidates.sort(key=lambda item: item[0])
        started_at = ts_str_candidates[0][1]
        ended_at = ts_str_candidates[-1][1]
    if len(ts_candidates) >= 2:
        duration_s = round(max(0.0, max(ts_candidates) - min(ts_candidates)), 2)

    fast_action_steps = 0
    ttft_values: list[float] = []
    action_total = 0
    action_success = 0
    action_failed = 0
    verb_counter: Counter[str] = Counter()

    # UIA @eN 统计
    pointer_total = 0
    ref_total = 0
    coord_only_total = 0
    ref_success = 0
    ref_failed = 0
    stale_incidents: list[StaleRefIncident] = []

    # 反思统计
    reflect_elapsed: list[float] = []
    reflect_rtok_values: list[int] = []
    reflect_prompt_total = 0
    reflect_cached_total = 0
    reflect_hit_rates: list[float] = []
    reflect_points: list[ReflectionPoint] = []

    # Bash / Recall / Eviction / Interrupted / Arch upgrades
    bash_count = 0
    bash_failed = 0
    bash_blocked = 0
    recall_count = 0
    eviction_count = 0
    interrupted_count = 0
    ops_group_count = 0
    ops_group_substeps = 0
    screenshot_omitted_steps = 0

    failure_incidents: list[FailureIncident] = []
    loop_flagged = _detect_loop_step_indices(steps)

    for st in steps:
        st.failure_categories = []

        if st.kind == "fast_action":
            fast_action_steps += 1
            if st.metadata.get("ops_group"):
                ops_group_count += 1
                ops_group_substeps += int(st.metadata.get("ops_group_substeps") or len(st.actions))
            if st.metadata.get("screenshot_omitted"):
                screenshot_omitted_steps += 1
            if st.ttft_ms is not None and st.ttft_ms >= 0:
                ttft_values.append(st.ttft_ms)

            for act in st.actions:
                action_total += 1
                verb_counter[act.verb] += 1
                if act.ok:
                    action_success += 1
                else:
                    action_failed += 1
                    cat = classify_action_error(act.error)
                    if cat not in st.failure_categories:
                        st.failure_categories.append(cat)
                    failure_incidents.append(
                        FailureIncident(
                            category=cat,
                            step_index=st.index,
                            turn_index=st.turn_index,
                            kind="fast_action",
                            ts_str=act.ts_str or st.ts_str,
                            command=act.raw,
                            detail=act.error or "动作执行返回失败",
                        )
                    )

                if act.is_pointer_action:
                    pointer_total += 1
                    if act.uses_ref:
                        ref_total += 1
                        if act.ok:
                            ref_success += 1
                        else:
                            ref_failed += 1
                    else:
                        coord_only_total += 1
                elif act.uses_ref:
                    # 非典型指针动词但显式带 @eN 引用的情况也计入 ref 统计
                    ref_total += 1
                    if act.ok:
                        ref_success += 1
                    else:
                        ref_failed += 1

                if act.is_stale_ref or (not act.ok and act.error and _STALE_REF_RE.search(act.error)):
                    stale_incidents.append(
                        StaleRefIncident(
                            step_index=st.index,
                            turn_index=st.turn_index,
                            step_num=st.step_num,
                            ts_str=act.ts_str or st.ts_str,
                            verb=act.verb,
                            raw=act.raw,
                            refs=list(act.refs),
                            error=act.error or "STALE_REF",
                        )
                    )

            if st.interrupted:
                interrupted_count += 1
                if FAILURE_INTERRUPTED not in st.failure_categories:
                    st.failure_categories.append(FAILURE_INTERRUPTED)
                failure_incidents.append(
                    FailureIncident(
                        category=FAILURE_INTERRUPTED,
                        step_index=st.index,
                        turn_index=st.turn_index,
                        kind="fast_action",
                        ts_str=st.ts_str,
                        command=st.raw_text.splitlines()[0] if st.raw_text else "fast_action",
                        detail="快路径执行期间被用户中断或取消",
                    )
                )

        elif st.kind == "reflection":
            ms = st.elapsed_ms if st.elapsed_ms is not None else 0.0
            reflect_elapsed.append(ms)
            if st.reasoning_tokens is not None:
                reflect_rtok_values.append(st.reasoning_tokens)
            if st.prompt_tokens is not None and st.prompt_tokens > 0:
                reflect_prompt_total += st.prompt_tokens
                if st.cached_tokens is not None:
                    reflect_cached_total += st.cached_tokens
            if st.cache_hit_rate is not None:
                reflect_hit_rates.append(st.cache_hit_rate)
            dec = st.decision or {}
            reflect_points.append(
                ReflectionPoint(
                    step_index=st.index,
                    turn_index=st.turn_index,
                    step_num=st.step_num,
                    ts_str=st.ts_str,
                    elapsed_ms=round(ms, 2),
                    reasoning_tokens=st.reasoning_tokens,
                    prompt_tokens=st.prompt_tokens,
                    cached_tokens=st.cached_tokens,
                    cache_hit_rate=st.cache_hit_rate,
                    task_completed=dec.get("task_completed") if "task_completed" in dec else None,
                    should_continue=dec.get("should_continue") if "should_continue" in dec else None,
                    plan_preview=str(dec.get("next_action_plan") or "")[:120],
                )
            )
            if st.interrupted:
                interrupted_count += 1
                if FAILURE_INTERRUPTED not in st.failure_categories:
                    st.failure_categories.append(FAILURE_INTERRUPTED)
                failure_incidents.append(
                    FailureIncident(
                        category=FAILURE_INTERRUPTED,
                        step_index=st.index,
                        turn_index=st.turn_index,
                        kind="reflection",
                        ts_str=st.ts_str,
                        command="LOW_THINK_REFLECT",
                        detail="慢路径反思被用户中断",
                    )
                )

        elif st.kind == "bash":
            bash_count += 1
            if st.bash_blocked:
                bash_blocked += 1
                st.failure_categories.append(FAILURE_SAFETY_BLOCKED)
                failure_incidents.append(
                    FailureIncident(
                        category=FAILURE_SAFETY_BLOCKED,
                        step_index=st.index,
                        turn_index=st.turn_index,
                        kind="bash",
                        ts_str=st.ts_str,
                        command=st.bash_command[:180],
                        detail=st.bash_stderr.strip() or "高危命令已被安全护栏拦截",
                    )
                )
            elif st.bash_exit_code is not None and st.bash_exit_code != 0:
                bash_failed += 1
                st.failure_categories.append(FAILURE_BASH_ERROR)
                err_detail = (st.bash_stderr or st.bash_stdout or "").strip()
                failure_incidents.append(
                    FailureIncident(
                        category=FAILURE_BASH_ERROR,
                        step_index=st.index,
                        turn_index=st.turn_index,
                        kind="bash",
                        ts_str=st.ts_str,
                        command=st.bash_command[:180],
                        detail=f"退出码 {st.bash_exit_code}" + (f"：{err_detail[:220]}" if err_detail else ""),
                    )
                )

        elif st.kind == "recall":
            recall_count += 1

        elif st.kind == "eviction":
            eviction_count += 1

        elif st.kind == "interrupted":
            interrupted_count += 1
            st.failure_categories.append(FAILURE_INTERRUPTED)
            failure_incidents.append(
                FailureIncident(
                    category=FAILURE_INTERRUPTED,
                    step_index=st.index,
                    turn_index=st.turn_index,
                    kind="interrupted",
                    ts_str=st.ts_str,
                    command="interrupted",
                    detail=st.raw_text or "任务中断",
                )
            )

        elif st.status == "error":
            err_txt = str(st.metadata.get("error") or st.raw_text or st.subtitle)
            cat = FAILURE_OTHER
            if _SAFETY_RE.search(err_txt):
                cat = FAILURE_SAFETY_BLOCKED
            elif _UIPI_RE.search(err_txt):
                cat = FAILURE_UIPI
            elif _STALE_REF_RE.search(err_txt):
                cat = FAILURE_STALE_REF
            st.failure_categories.append(cat)
            failure_incidents.append(
                FailureIncident(
                    category=cat,
                    step_index=st.index,
                    turn_index=st.turn_index,
                    kind=st.kind,
                    ts_str=st.ts_str,
                    command=st.title,
                    detail=err_txt[:220],
                )
            )

        # 循环/停滞告警归因
        if st.index in loop_flagged:
            if FAILURE_LOOP_WARNING not in st.failure_categories:
                st.failure_categories.append(FAILURE_LOOP_WARNING)
            if st.status == "ok" or st.status == "info":
                st.status = "warning"
            failure_incidents.append(
                FailureIncident(
                    category=FAILURE_LOOP_WARNING,
                    step_index=st.index,
                    turn_index=st.turn_index,
                    kind=st.kind,
                    ts_str=st.ts_str,
                    command=st.title,
                    detail=loop_flagged[st.index],
                )
            )

    uia_metrics = UiaRefMetrics(
        pointer_action_total=pointer_total,
        ref_action_total=ref_total,
        coord_only_action_total=coord_only_total,
        ref_adoption_rate=round(ref_total / pointer_total, 4) if pointer_total > 0 else None,
        ref_success_count=ref_success,
        ref_failed_count=ref_failed,
        ref_hit_rate=round(ref_success / ref_total, 4) if ref_total > 0 else None,
        stale_ref_count=len(stale_incidents),
        stale_ref_rate_of_refs=round(len(stale_incidents) / ref_total, 4) if ref_total > 0 else None,
        stale_ref_rate_of_pointer=round(len(stale_incidents) / pointer_total, 4) if pointer_total > 0 else None,
        stale_ref_incidents=stale_incidents,
    )

    reflect_metrics = ReflectionMetrics(
        latency=compute_latency_stats(reflect_elapsed),
        buckets=build_reflection_buckets(reflect_elapsed),
        total_reasoning_tokens=sum(reflect_rtok_values),
        mean_reasoning_tokens=round(sum(reflect_rtok_values) / len(reflect_rtok_values), 2)
        if reflect_rtok_values
        else None,
        max_reasoning_tokens=max(reflect_rtok_values) if reflect_rtok_values else None,
        total_prompt_tokens=reflect_prompt_total,
        total_cached_tokens=reflect_cached_total,
        cache_hit_rate=round(reflect_cached_total / reflect_prompt_total, 4)
        if reflect_prompt_total > 0
        else None,
        mean_cache_hit_rate=round(sum(reflect_hit_rates) / len(reflect_hit_rates), 4)
        if reflect_hit_rates
        else None,
        points=reflect_points,
    )

    failure_metrics = _aggregate_failures(failure_incidents)

    return RunDiagnosticsSummary(
        session_id=loaded.run_id,
        run_dir=loaded.run_dir,
        source_format=loaded.source_format,
        coord_space=loaded.coord_space_resolved,
        coord_space_reason=loaded.coord_space_reason,
        started_at=started_at,
        ended_at=ended_at,
        duration_s=duration_s,
        turn_count=len(loaded.turns),
        step_count=len(steps),
        fast_action_steps=fast_action_steps,
        action_total=action_total,
        action_success=action_success,
        action_failed=action_failed,
        action_success_rate=round(action_success / action_total, 4) if action_total > 0 else None,
        screenshot_count=len(frames),
        missing_frame_count=sum(1 for f in frames if not f.exists),
        bash_count=bash_count,
        bash_failed_count=bash_failed,
        bash_blocked_count=bash_blocked,
        recall_count=recall_count,
        eviction_count=eviction_count,
        interrupted_count=interrupted_count,
        ops_group_count=ops_group_count,
        ops_group_substeps=ops_group_substeps,
        screenshot_omitted_steps=screenshot_omitted_steps,
        corrupt_line_count=loaded.corrupt_line_count,
        verb_counts=dict(verb_counter.most_common()),
        ttft=compute_latency_stats(ttft_values),
        uia_refs=uia_metrics,
        reflection=reflect_metrics,
        failures=failure_metrics,
        parse_warnings=list(loaded.parse_warnings),
    )


def compute_batch_summary(runs_root: str, runs: list[LoadedRun]) -> BatchDiagnosticsSummary:
    """对多个已加载的会话进行横向聚合，生成全局评测总览。"""
    summaries = [r.summary for r in runs if r.summary is not None]
    active_runs = sum(1 for s in summaries if s.step_count > 0 or s.screenshot_count > 0)
    empty_runs = len(summaries) - active_runs

    total_turns = sum(s.turn_count for s in summaries)
    total_steps = sum(s.step_count for s in summaries)
    total_actions = sum(s.action_total for s in summaries)
    total_actions_success = sum(s.action_success for s in summaries)
    total_screenshots = sum(s.screenshot_count for s in summaries)
    total_pointer = sum(s.uia_refs.pointer_action_total for s in summaries)
    total_ref = sum(s.uia_refs.ref_action_total for s in summaries)
    total_ref_success = sum(s.uia_refs.ref_success_count for s in summaries)
    total_stale = sum(s.uia_refs.stale_ref_count for s in summaries)

    all_reflect_ms: list[float] = []
    total_prompt = 0
    total_cached = 0
    cat_counter: Counter[str] = Counter()
    total_failures = 0

    for s in summaries:
        all_reflect_ms.extend(p.elapsed_ms for p in s.reflection.points)
        total_prompt += s.reflection.total_prompt_tokens
        total_cached += s.reflection.total_cached_tokens
        total_failures += s.failures.total_failures
        for fc in s.failures.categories:
            cat_counter[fc.category] += fc.count

    ordered_cats = sorted(
        cat_counter.keys(),
        key=lambda c: (-cat_counter[c], FAILURE_CATEGORY_ORDER.index(c) if c in FAILURE_CATEGORY_ORDER else 999),
    )
    failure_categories = [
        FailureCategorySummary(
            category=c,
            count=cat_counter[c],
            ratio=round(cat_counter[c] / total_failures, 4) if total_failures > 0 else 0.0,
            step_indices=[],
        )
        for c in ordered_cats
    ]

    return BatchDiagnosticsSummary(
        runs_root=runs_root,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        total_runs=len(summaries),
        active_runs=active_runs,
        empty_runs=empty_runs,
        total_turns=total_turns,
        total_steps=total_steps,
        total_actions=total_actions,
        total_actions_success=total_actions_success,
        overall_action_success_rate=round(total_actions_success / total_actions, 4)
        if total_actions > 0
        else None,
        total_screenshots=total_screenshots,
        total_pointer_actions=total_pointer,
        total_ref_actions=total_ref,
        total_ref_success=total_ref_success,
        overall_ref_adoption_rate=round(total_ref / total_pointer, 4) if total_pointer > 0 else None,
        overall_ref_hit_rate=round(total_ref_success / total_ref, 4) if total_ref > 0 else None,
        total_stale_refs=total_stale,
        total_reflections=len(all_reflect_ms),
        reflection_latency=compute_latency_stats(all_reflect_ms),
        total_prompt_tokens=total_prompt,
        total_cached_tokens=total_cached,
        overall_cache_hit_rate=round(total_cached / total_prompt, 4) if total_prompt > 0 else None,
        total_failures=total_failures,
        failure_categories=failure_categories,
        run_summaries=summaries,
    )
