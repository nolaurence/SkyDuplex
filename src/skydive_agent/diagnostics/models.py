"""SkyDuplex 会话离线诊断与评测回放的数据模型定义。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


# 指针/坐标交互类动作集合，用于统计 UIA @eN 采用率与命中率
POINTER_ACTION_VERBS: frozenset[str] = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "mouse_down",
        "mouse_up",
    }
)

# 失败归因标准中文分类常量（顺序即默认展示顺序）
FAILURE_STALE_REF = "STALE_REF 引用失效"
FAILURE_UIPI = "Windows UIPI 权限拦截"
FAILURE_SAFETY_BLOCKED = "安全策略拦截"
FAILURE_BASH_ERROR = "Bash/PowerShell 命令失败"
FAILURE_EXECUTOR_ERROR = "动作执行器异常"
FAILURE_INTERRUPTED = "任务中断/取消"
FAILURE_LOOP_WARNING = "循环/停滞告警"
FAILURE_OTHER = "其他错误"

FAILURE_CATEGORY_ORDER: tuple[str, ...] = (
    FAILURE_STALE_REF,
    FAILURE_UIPI,
    FAILURE_SAFETY_BLOCKED,
    FAILURE_BASH_ERROR,
    FAILURE_EXECUTOR_ERROR,
    FAILURE_INTERRUPTED,
    FAILURE_LOOP_WARNING,
    FAILURE_OTHER,
)


@dataclass
class FrameRef:
    """单张截屏帧的元数据与路径引用。"""

    seq: int
    label: str
    file: str
    abs_path: str
    exists: bool
    width: int = 0
    height: int = 0
    ts: float = 0.0
    ts_str: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ActionOverlay:
    """映射到截图画布坐标系（0..100 百分比与原始坐标）的落点/路径标注。"""

    kind: str  # "point" | "drag" | "polyline" | "circle" | "ellipse"
    verb: str
    label: str
    coord_space: str  # "pixel" | "1000"
    ok: bool = True
    error: str | None = None
    ref: str | None = None
    ref2: str | None = None
    ref_label: str = ""
    x_pct: float | None = None
    y_pct: float | None = None
    x2_pct: float | None = None
    y2_pct: float | None = None
    rx_pct: float | None = None
    ry_pct: float | None = None
    points_pct: list[list[float]] = field(default_factory=list)
    raw_x: float | None = None
    raw_y: float | None = None
    raw_x2: float | None = None
    raw_y2: float | None = None
    dx: int | None = None
    dy: int | None = None
    button: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ActionItem:
    """单条快路径动作命令及其执行结果。"""

    raw: str
    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    error: str | None = None
    elapsed_ms: float = 0.0
    simulated: bool = False
    ts_str: str = ""
    uses_ref: bool = False
    refs: list[str] = field(default_factory=list)
    is_pointer_action: bool = False
    is_stale_ref: bool = False
    overlay: ActionOverlay | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass
class TimelineStep:
    """时间轴上的单个结构化事件步骤。"""

    index: int  # 1-based 时间轴序号
    event_idx: int
    event_id: str
    turn_index: int
    turn_goal: str
    kind: str  # user_input | fast_action | reflection | bash | recall | eviction | screenshot | summary | watch | interrupted | other
    step_num: int | None = None
    ts: float = 0.0
    ts_str: str = ""
    rel_time_s: float = 0.0
    title: str = ""
    subtitle: str = ""
    status: str = "info"  # ok | error | warning | info
    ttft_ms: float | None = None
    elapsed_ms: float | None = None
    before_frame: FrameRef | None = None
    after_frame: FrameRef | None = None
    extra_frames: list[FrameRef] = field(default_factory=list)
    raw_text: str = ""
    source: str = ""
    actions: list[ActionItem] = field(default_factory=list)
    decision: dict[str, Any] | None = None
    reasoning_summary: str = ""
    reasoning_tokens: int | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    cache_hit_rate: float | None = None
    bash_command: str = ""
    bash_exit_code: int | None = None
    bash_blocked: bool = False
    bash_stdout: str = ""
    bash_stderr: str = ""
    interrupted: bool = False
    failure_categories: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UserTurn:
    """按用户输入划分的单个任务回合。"""

    turn_index: int
    source: str
    text: str
    ts: float = 0.0
    ts_str: str = ""
    duration_s: float = 0.0
    step_count: int = 0
    action_count: int = 0
    failed_action_count: int = 0
    reflection_count: int = 0
    bash_count: int = 0
    completed: bool = False
    interrupted: bool = False
    first_step_index: int = 0
    last_step_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LatencyStats:
    """延迟分布基础统计（单位：毫秒）。"""

    count: int = 0
    total_ms: float = 0.0
    mean_ms: float | None = None
    p50_ms: float | None = None
    p95_ms: float | None = None
    min_ms: float | None = None
    max_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HistogramBucket:
    """耗时直方图分桶项。"""

    label: str
    min_ms: float
    max_ms: float | None
    count: int = 0
    ratio: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StaleRefIncident:
    """单次 STALE_REF 引用失效明细。"""

    step_index: int
    turn_index: int
    step_num: int | None
    ts_str: str
    verb: str
    raw: str
    refs: list[str]
    error: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UiaRefMetrics:
    """UIA `@eN` 元素引用命中率与 `STALE_REF` 专项诊断指标。"""

    pointer_action_total: int = 0
    ref_action_total: int = 0
    coord_only_action_total: int = 0
    ref_adoption_rate: float | None = None
    ref_success_count: int = 0
    ref_failed_count: int = 0
    ref_hit_rate: float | None = None
    stale_ref_count: int = 0
    stale_ref_rate_of_refs: float | None = None
    stale_ref_rate_of_pointer: float | None = None
    stale_ref_incidents: list[StaleRefIncident] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReflectionPoint:
    """单次反思事件的时间序列数据点。"""

    step_index: int
    turn_index: int
    step_num: int | None
    ts_str: str
    elapsed_ms: float
    reasoning_tokens: int | None = None
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    cache_hit_rate: float | None = None
    task_completed: bool | None = None
    should_continue: bool | None = None
    plan_preview: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReflectionMetrics:
    """慢路径反思（Reflection）耗时分布与 Token 效率统计。"""

    latency: LatencyStats = field(default_factory=LatencyStats)
    buckets: list[HistogramBucket] = field(default_factory=list)
    total_reasoning_tokens: int = 0
    mean_reasoning_tokens: float | None = None
    max_reasoning_tokens: int | None = None
    total_prompt_tokens: int = 0
    total_cached_tokens: int = 0
    cache_hit_rate: float | None = None
    mean_cache_hit_rate: float | None = None
    points: list[ReflectionPoint] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FailureIncident:
    """单条失败、拦截、中断或告警事件明细。"""

    category: str
    step_index: int
    turn_index: int
    kind: str
    ts_str: str
    command: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FailureCategorySummary:
    """按失败归因聚合的统计项。"""

    category: str
    count: int
    ratio: float
    step_indices: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FailureMetrics:
    """失败归因汇总统计与明细清单。"""

    total_failures: int = 0
    categories: list[FailureCategorySummary] = field(default_factory=list)
    incidents: list[FailureIncident] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunDiagnosticsSummary:
    """单个会话的完整离线诊断评测指标汇总。"""

    session_id: str
    run_dir: str
    source_format: str  # "events.jsonl" | "history.txt" | "empty"
    coord_space: str  # "pixel" | "1000"
    coord_space_reason: str = ""
    started_at: str = ""
    ended_at: str = ""
    duration_s: float = 0.0
    turn_count: int = 0
    step_count: int = 0
    fast_action_steps: int = 0
    action_total: int = 0
    action_success: int = 0
    action_failed: int = 0
    action_success_rate: float | None = None
    screenshot_count: int = 0
    missing_frame_count: int = 0
    bash_count: int = 0
    bash_failed_count: int = 0
    bash_blocked_count: int = 0
    recall_count: int = 0
    eviction_count: int = 0
    interrupted_count: int = 0
    ops_group_count: int = 0
    ops_group_substeps: int = 0
    screenshot_omitted_steps: int = 0
    corrupt_line_count: int = 0
    verb_counts: dict[str, int] = field(default_factory=dict)
    ttft: LatencyStats = field(default_factory=LatencyStats)
    uia_refs: UiaRefMetrics = field(default_factory=UiaRefMetrics)
    reflection: ReflectionMetrics = field(default_factory=ReflectionMetrics)
    failures: FailureMetrics = field(default_factory=FailureMetrics)
    parse_warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LoadedRun:
    """加载并完成指标计算的完整会话对象。"""

    run_id: str
    run_dir: str
    source_format: str
    coord_space_requested: str
    coord_space_resolved: str
    coord_space_reason: str
    corrupt_line_count: int = 0
    parse_warnings: list[str] = field(default_factory=list)
    frames: list[FrameRef] = field(default_factory=list)
    turns: list[UserTurn] = field(default_factory=list)
    steps: list[TimelineStep] = field(default_factory=list)
    summary: RunDiagnosticsSummary | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "run_dir": self.run_dir,
            "source_format": self.source_format,
            "coord_space_requested": self.coord_space_requested,
            "coord_space_resolved": self.coord_space_resolved,
            "coord_space_reason": self.coord_space_reason,
            "corrupt_line_count": self.corrupt_line_count,
            "parse_warnings": list(self.parse_warnings),
            "frames": [f.to_dict() for f in self.frames],
            "turns": [t.to_dict() for t in self.turns],
            "steps": [s.to_dict() for s in self.steps],
            "summary": self.summary.to_dict() if self.summary else None,
        }


@dataclass
class BatchDiagnosticsSummary:
    """批量扫描多个会话目录的横向汇总评测结果。"""

    runs_root: str
    generated_at: str
    total_runs: int = 0
    active_runs: int = 0
    empty_runs: int = 0
    total_turns: int = 0
    total_steps: int = 0
    total_actions: int = 0
    total_actions_success: int = 0
    overall_action_success_rate: float | None = None
    total_screenshots: int = 0
    total_pointer_actions: int = 0
    total_ref_actions: int = 0
    total_ref_success: int = 0
    overall_ref_adoption_rate: float | None = None
    overall_ref_hit_rate: float | None = None
    total_stale_refs: int = 0
    total_reflections: int = 0
    reflection_latency: LatencyStats = field(default_factory=LatencyStats)
    total_prompt_tokens: int = 0
    total_cached_tokens: int = 0
    overall_cache_hit_rate: float | None = None
    total_failures: int = 0
    failure_categories: list[FailureCategorySummary] = field(default_factory=list)
    run_summaries: list[RunDiagnosticsSummary] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
