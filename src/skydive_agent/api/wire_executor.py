"""Wire 执行器适配器模块：连接 `SkyDiveRuntime` 动作流与桌面/移动客户端。

职责：
  - 覆盖层视觉命令（`_OVERLAY_VERBS`）：走免 ACK 的 `ink.draw` 快速流通道，dry-run 下同样即时渲染；
  - `say`/`open_app`/`open_url` 及几何绘图原语：结合虚拟光标与墨迹回显，按模式路由到本地或模拟结果；
  - 远程桌面线协议指令：完成协议翻译、安全审批事件、虚拟光标播报、ACK 超时等待、
    无帧映射/无辅助功能权限时的本地执行回退，以及 `clock.report` 全链路耗时上报。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Protocol

from ..actions.executor import ActionExecutor, MacOSExecutor, make_platform_executor
from ..agent.runtime import _OVERLAY_VERBS
from ..types import ActionCommand, ActionResult, ScreenFrame
from .command_translator import translate_command_to_skydive
from .overlay_ink import (
    INK_STROKE_TTL_MS,
    INK_STROKE_WIDTH,
    build_ink_payload,
    build_ink_stroke,
    frame_size,
)

# 几何绘图与按压类原语动词
_DRAWING_PRIMITIVE_VERBS: frozenset[str] = frozenset({"stroke", "circle", "ellipse", "mouse_down", "mouse_up"})

# Android 或无客户端视频帧时可直接走本地执行器的常规操作动词
_DIRECT_LOCAL_VERBS: frozenset[str] = frozenset(
    {
        "move",
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type",
        "press",
        "hotkey",
        "wait",
    }
)

# 客户端返回以下错误时，非 dry-run 模式下自动无缝回退到本地平台执行器
_FALLBACK_CLIENT_ERRORS: frozenset[str] = frozenset({"no_frame_mapping", "accessibility_not_granted"})


class WireSessionProtocol(Protocol):
    """`SkydiveWireExecutor` 依赖的最小会话接口契约（便于解耦与单元测试）。"""

    mode: str
    display_id: int
    latest_app_frame: ScreenFrame | None
    latest_app_seq: int
    client_capabilities: set[str]
    runtime: Any

    def _resolved_target(self) -> str: ...
    def next_cmd_id(self) -> str: ...
    async def emit(self, kind: str, **data: Any) -> None: ...
    async def set_label(self, label: str, detail: str | None = None) -> None: ...
    async def request_cmd(self, cmd_id: str, item: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any] | None: ...
    def consume_asr_elapsed_ms(self) -> float | None: ...
    def mark_fast_said(self) -> None: ...
    def append_task_note(self, note: str) -> None: ...


class SkydiveWireExecutor:
    """将 `SkyDiveRuntime` 快速动作流桥接到客户端 WebSocket 或本地平台执行器的适配器。"""

    def __init__(
        self,
        session: WireSessionProtocol | Any,
        *,
        translator: Callable[..., tuple[str | None, dict[str, Any] | None]] | None = None,
        ink_payload_builder: Callable[..., dict[str, Any]] | None = None,
        ink_stroke_builder: Callable[..., tuple[list[list[float]], str, int, int]] | None = None,
        local_macos_cls: type[MacOSExecutor] | None = None,
        platform_executor_factory: Callable[..., ActionExecutor] | None = None,
        cmd_timeout_s: float = 30.0,
    ) -> None:
        self._session = session
        self._translator = translator or translate_command_to_skydive
        self._ink_payload_builder = ink_payload_builder or build_ink_payload
        self._ink_stroke_builder = ink_stroke_builder or build_ink_stroke
        self._platform_executor_factory = platform_executor_factory or make_platform_executor
        self._cmd_timeout_s = cmd_timeout_s

        base_rt = getattr(session, "base_runtime", None) or session.runtime
        macos_cls = local_macos_cls or MacOSExecutor
        self._local_macos = macos_cls(coord_space=base_rt.cfg.agent.coord_space)
        self._alt_executors: dict[tuple[str, str], ActionExecutor] = {}

    def _local_executor(self) -> ActionExecutor:
        """按当前解析出的目标设备返回对应本地平台执行器并做实例缓存。"""
        target = self._session._resolved_target()
        if target == "macos":
            return self._local_macos
        cfg_a = self._session.runtime.cfg.agent
        key = (target, cfg_a.adb_serial)
        ex = self._alt_executors.get(key)
        if ex is None:
            ex = self._platform_executor_factory(
                target=target,
                dry_run=False,
                coord_space=cfg_a.coord_space,
                adb_serial=cfg_a.adb_serial,
                adb_path=cfg_a.adb_path,
            )
            self._alt_executors[key] = ex
        return ex

    async def _emit_virtual_cursor(self, x: float, y: float, fw: int, fh: int, verb: str) -> None:
        """当配置开启且客户端支持虚拟光标时，先播报 `cursor.move` 视觉轨迹。"""
        if not (
            self._session.runtime.cfg.agent.virtual_cursor
            and "virtual_cursor" in self._session.client_capabilities
        ):
            return
        await self._session.emit(
            "cursor.move",
            x=int(round(x)),
            y=int(round(y)),
            nx=round(min(1.0, max(0.0, float(x) / max(1.0, float(fw)))), 4),
            ny=round(min(1.0, max(0.0, float(y) / max(1.0, float(fh)))), 4),
            verb=verb,
            display=self._session.display_id,
        )

    async def _execute_overlay(self, cmd: ActionCommand, frame: ScreenFrame | None, t0: float) -> ActionResult:
        """纯视觉覆盖层指令：永不阻塞等待系统 ACK，dry-run 或首帧前也立即流出。"""
        use_frame = self._session.latest_app_frame or frame
        payload = self._ink_payload_builder(
            cmd,
            use_frame,
            self._session.runtime.cfg.agent.coord_space,
            model_frame=frame,
        )
        await self._session.emit("ink.draw", **payload)
        if cmd.verb.lower() == "caption":
            self._session.append_task_note(cmd.args["text"])
        return ActionResult(
            command=cmd,
            ok=True,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            simulated=False,
        )

    async def _execute_say(self, cmd: ActionCommand, t0: float) -> ActionResult:
        """播报语音/气泡文本并记录任务备注。"""
        text = str(cmd.args.get("text", "")).strip()
        if text:
            print(f"[SAY] {text}", flush=True)
            self._session.mark_fast_said()
            await self._session.emit("say", text=text)
            self._session.append_task_note(text)
        return ActionResult(
            command=cmd,
            ok=True,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            simulated=False,
        )

    async def _execute_open_local(
        self,
        cmd: ActionCommand,
        frame: ScreenFrame | None,
        t0: float,
    ) -> ActionResult:
        """在服务端本地执行 `open_app` / `open_url` 并向前端发送提示气泡。"""
        verb = cmd.verb.lower()
        target_text = str(cmd.args.get("text", "")).strip()
        if verb == "open_app":
            print(f"[APP] open_app {target_text}", flush=True)
            await self._session.emit("say", text=f"Opening {target_text}")
        else:
            print(f"[URL] open_url {target_text}", flush=True)
            await self._session.emit("say", text=f"Opening {target_text[:60]}")
        if self._session.mode == "dry-run":
            return ActionResult(
                command=cmd,
                ok=True,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                simulated=True,
            )
        return await self._local_executor().execute(cmd, frame)

    async def _execute_drawing_primitive(
        self,
        cmd: ActionCommand,
        frame: ScreenFrame | None,
        t0: float,
    ) -> ActionResult:
        """执行几何绘图原语：桌面端同步发送平滑墨迹与虚拟光标，随后按模式执行本地鼠标绘制。"""
        verb = cmd.verb.lower()
        is_android = self._session._resolved_target() == "android"
        use_frame = frame if is_android else (self._session.latest_app_frame or frame)
        if verb in ("stroke", "circle", "ellipse") and not is_android:
            pts, color, fw, fh = self._ink_stroke_builder(
                cmd,
                use_frame,
                self._session.runtime.cfg.agent.coord_space,
                model_frame=frame,
            )
            if len(pts) >= 2:
                end_pt = pts[-1]
                await self._emit_virtual_cursor(end_pt[0], end_pt[1], fw, fh, verb)
                await self._session.emit(
                    "ink.draw",
                    shape="path",
                    color=color,
                    ttl_ms=INK_STROKE_TTL_MS,
                    params={"points": pts, "frame_w": fw, "frame_h": fh, "width": INK_STROKE_WIDTH},
                )
        if self._session.mode == "dry-run":
            return ActionResult(
                command=cmd,
                ok=True,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                simulated=True,
            )
        return await self._local_executor().execute(cmd, use_frame)

    async def _execute_direct_local(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        """Android ADB 目标或无客户端视频流时直接本地执行，并发送触控涟漪坐标。"""
        if frame and frame.width > 0 and frame.height > 0:
            if "x" in cmd.args and "y" in cmd.args:
                await self._session.emit(
                    "touch.ripple",
                    nx=max(0.0, min(1.0, float(cmd.args["x"]) / frame.width)),
                    ny=max(0.0, min(1.0, float(cmd.args["y"]) / frame.height)),
                )
            elif "x2" in cmd.args and "y2" in cmd.args:
                await self._session.emit(
                    "touch.ripple",
                    nx=max(0.0, min(1.0, float(cmd.args["x2"]) / frame.width)),
                    ny=max(0.0, min(1.0, float(cmd.args["y2"]) / frame.height)),
                )
        return await self._local_executor().execute(cmd, frame)

    async def _execute_wire_command(
        self,
        cmd: ActionCommand,
        frame: ScreenFrame | None,
        t0: float,
    ) -> ActionResult:
        """将动作翻译为客户端线协议并下发等待 ACK，必要时回退本地执行并上报耗时。"""
        verb = cmd.verb.lower()
        use_frame = self._session.latest_app_frame or frame
        wire_line, target = self._translator(
            cmd,
            use_frame,
            display_id=self._session.display_id,
            coord_space=self._session.runtime.cfg.agent.coord_space,
            model_frame=frame,
        )
        if wire_line is None:
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

        cmd_id = self._session.next_cmd_id()
        await self._session.emit("computer.safety.started", cmd_id=cmd_id)
        await self._session.emit(
            "computer.safety.finished",
            cmd_id=cmd_id,
            outcome="allow",
            risk=0.05,
            reason="skydive-agent fast action",
        )
        await self._session.set_label("Working", detail="Action")

        item: dict[str, Any] = {
            "cmd_id": cmd_id,
            "line": wire_line,
            "seq": self._session.latest_app_seq,
            "frame_seq": self._session.latest_app_seq,
            "mode": self._session.mode,
        }
        if target is not None:
            item["target"] = target
            if self._session._resolved_target() != "android":
                fw, fh = frame_size(use_frame)
                await self._emit_virtual_cursor(
                    int(target.get("x", 0)),
                    int(target.get("y", 0)),
                    fw,
                    fh,
                    verb,
                )

        t_dispatch = time.perf_counter()
        reply = await self._session.request_cmd(cmd_id, item, timeout=self._cmd_timeout_s)
        ack_ms = round((time.perf_counter() - t_dispatch) * 1000.0, 1)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = bool(reply and reply.get("ok") is True)
        err = None if ok else ((reply or {}).get("error") or "no acknowledgement")
        raw_exec_ms = (reply or {}).get("exec_ms")
        client_exec_ms = (
            round(float(raw_exec_ms), 1)
            if isinstance(raw_exec_ms, (int, float)) and not isinstance(raw_exec_ms, bool) and raw_exec_ms >= 0
            else None
        )
        local_fb_ms: float | None = None

        if not ok and err in _FALLBACK_CLIENT_ERRORS and self._session.mode != "dry-run":
            # 客户端缺少录屏帧映射或辅助功能授权时，无缝回退到本机平台执行器
            print(f"[EXEC] App returned {err} for `{cmd.raw}`; falling back to local executor", flush=True)
            t_fb0 = time.perf_counter()
            local_res = await self._local_executor().execute(cmd, frame)
            local_fb_ms = round((time.perf_counter() - t_fb0) * 1000.0, 1)
            ok = local_res.ok
            err = local_res.error
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        raw_ttft = getattr(self._session.runtime.llm, "last_ttft_ms", None)
        realtime = getattr(self._session, "_realtime", None)
        if raw_ttft is None and realtime is not None:
            raw_ttft = getattr(realtime, "last_ttft_ms", None)
        ttft_ms = (
            round(float(raw_ttft), 1)
            if isinstance(raw_ttft, (int, float)) and not isinstance(raw_ttft, bool) and raw_ttft > 0
            else None
        )
        asr_ms = self._session.consume_asr_elapsed_ms()
        net_ms = round(max(0.0, ack_ms - client_exec_ms), 1) if client_exec_ms is not None else None

        await self._session.emit(
            "clock.report",
            cmd_id=cmd_id,
            asr_ms=asr_ms,
            obs=None,
            net=net_ms,
            inf=ttft_ms,
            ack_ms=ack_ms,
            line=None,
            disp=ack_ms,
            app=client_exec_ms,
            fb=local_fb_ms,
        )
        return ActionResult(
            command=cmd,
            ok=ok,
            error=err,
            elapsed_ms=elapsed_ms,
            simulated=(self._session.mode == "dry-run"),
        )

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        """按动词类别分派动作到最合适的执行通道并返回 `ActionResult`。"""
        t0 = time.perf_counter()
        verb = cmd.verb.lower()

        if verb in ("noop", "escalate"):
            return ActionResult(
                command=cmd,
                ok=True,
                elapsed_ms=0.0,
                simulated=(self._session.mode == "dry-run"),
            )
        if verb in _OVERLAY_VERBS:
            return await self._execute_overlay(cmd, frame, t0)
        if verb == "say":
            return await self._execute_say(cmd, t0)
        if verb in ("open_app", "open_url"):
            return await self._execute_open_local(cmd, frame, t0)
        if verb in _DRAWING_PRIMITIVE_VERBS:
            return await self._execute_drawing_primitive(cmd, frame, t0)

        target_kind = self._session._resolved_target()
        if (target_kind == "android" or self._session.latest_app_frame is None) and (
            verb == "done" or (self._session.mode != "dry-run" and verb in _DIRECT_LOCAL_VERBS)
        ):
            return await self._execute_direct_local(cmd, frame)

        return await self._execute_wire_command(cmd, frame, t0)


_SkydiveWireExecutor = SkydiveWireExecutor

__all__ = ["SkydiveWireExecutor", "WireSessionProtocol", "_SkydiveWireExecutor"]
