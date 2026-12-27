/**
 * 实时语音前台系统提示词、CUA 工具 Schema 及非阻塞异步工具调度器
 *
 * 核心原则：绝不阻塞语音主循环，所有桌面操作指令立即返回接受回执，
 * 后台由 Python Sidecar 异步执行并通过 task_event 回传进度。
 */

import type { RealtimeBridgeActions, ToolExecutionResult } from "./types";

export const CUA_SYSTEM_INSTRUCTIONS = `你是 SkyDuplex 的全双工实时语音前台助手。
你的职责是与用户自然、简短地语音交流，并通过异步工具调度后台桌面操控大脑（Python Sidecar）：
- run_cua(intent, mode): 下发新桌面任务或快捷动作（仅纯滚动/撤回/回车/切窗等无坐标快捷键用 mode="fast"；点击输入框/按钮、填写表单、在某处输入文本一律用 mode="auto"）。调用会立即返回，绝不等待任务完成。
  * 如果用户说“点一下这个输入框，输入 xxx”，请合并为一个完整 intent（如 "点击该输入框并输入：xxx"），mode="auto"。
  * 如果刚点完输入框，用户紧接着说“输入 xxx / 打字 xxx”，直接调用 run_cua(intent="输入：xxx", mode="auto")，原样保留用户要输入的精确文本，不要改写。
- steer_cua(taskId, feedback): 任务执行中收到用户纠偏（如“不对，点左边那个”）时立即调用。
- stop_cua(reason): 用户喊“停/别动/取消”时立即急停。
- confirm_cua(confirmId, approved): 遇到高危操作待确认时，根据用户口头“确认/取消”立即审批。
播报原则：简短自然（每次 1 句话），收到后台关键节点事件时再轻声汇报，不碎嘴刷屏。`;

export interface CuaToolSchema {
  type: "function";
  name: string;
  description: string;
  parameters: Record<string, unknown>;
}

export const OPENAI_STYLE_TOOLS: CuaToolSchema[] = [
  {
    type: "function",
    name: "run_cua",
    description: "异步下发新的桌面操控任务给后台执行引擎（立即返回，不阻塞对话）",
    parameters: {
      type: "object",
      properties: {
        intent: { type: "string", description: "用户要执行的桌面操作意图（输入文本时务必原样保留要输入的文字）" },
        mode: {
          type: "string",
          enum: ["fast", "auto"],
          description: "仅纯快捷键/滚动/回车选 fast；任何点击界面元素或输入文本都选 auto",
        },
      },
      required: ["intent"],
    },
  },
  {
    type: "function",
    name: "steer_cua",
    description: "向正在执行的桌面任务注入实时纠偏或补充指令",
    parameters: {
      type: "object",
      properties: {
        taskId: { type: "string", description: "当前任务 ID" },
        feedback: { type: "string", description: "用户的纠偏意见" },
      },
      required: ["feedback"],
    },
  },
  {
    type: "function",
    name: "stop_cua",
    description: "立即急停当前后台桌面操作并清空动作队列",
    parameters: {
      type: "object",
      properties: {
        reason: { type: "string", description: "停止原因" },
      },
    },
  },
  {
    type: "function",
    name: "confirm_cua",
    description: "根据用户语音确认或拒绝挂起的高危操作",
    parameters: {
      type: "object",
      properties: {
        confirmId: { type: "string", description: "高危审批 ID" },
        approved: { type: "boolean", description: "是否批准执行" },
      },
      required: ["confirmId", "approved"],
    },
  },
];

/** 转换为 MiniCPM-o 5.5 FC Duplex 所需的 tools 格式 */
export function buildMiniCpmO55Tools() {
  return OPENAI_STYLE_TOOLS.map((t) => ({
    type: "function",
    function: {
      name: t.name,
      description: t.description,
      parameters: t.parameters,
    },
  }));
}

/** 转换为 Google Gemini Live 所需的 functionDeclarations 格式 */
export function buildGeminiFunctionDeclarations() {
  return OPENAI_STYLE_TOOLS.map((t) => ({
    name: t.name,
    description: t.description,
    parameters: t.parameters,
  }));
}

/** 规范化用户填写的 API Key（去除首尾空白与可选 Bearer 前缀） */
export function normalizeApiKey(rawKey?: string): string {
  return (rawKey || "").trim().replace(/^Bearer\s+/i, "");
}

/** 宽容解析模型返回的工具调用参数（支持 JSON 字符串或已解析对象） */
export function parseToolArguments(argsRaw: string | Record<string, unknown>): Record<string, unknown> {
  if (typeof argsRaw === "string") {
    try {
      const parsed = JSON.parse(argsRaw);
      return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : {};
    } catch {
      return {};
    }
  }
  if (argsRaw && typeof argsRaw === "object") {
    return argsRaw;
  }
  return {};
}

export interface CuaToolExecutionState {
  activeTaskId: string | null;
  pendingConfirmId: string | null;
}

/**
 * 非阻塞执行前台语音模型发起的 CUA 工具调用，立即返回接受回执
 */
export function executeNonBlockingCuaTool(
  name: string,
  argsRaw: string | Record<string, unknown>,
  actions: RealtimeBridgeActions,
  state: CuaToolExecutionState
): ToolExecutionResult {
  const args = parseToolArguments(argsRaw);

  if (name === "run_cua") {
    const intent = String(args.intent || "").trim();
    const mode = args.mode === "fast" ? "fast" : "auto";
    if (!intent) return { accepted: false, error: "empty_intent" };
    const taskId = actions.onDispatchIntent(intent, mode);
    state.activeTaskId = taskId;
    return { accepted: true, async: true, taskId, message: "任务已异步提交给后台执行引擎" };
  }

  if (name === "steer_cua") {
    const feedback = String(args.feedback || "").trim();
    const tid = String(args.taskId || state.activeTaskId || "");
    if (feedback) {
      if (tid) {
        actions.onSteerTask(tid, feedback);
      } else {
        const newTid = actions.onDispatchIntent(feedback, "auto");
        state.activeTaskId = newTid;
        return { accepted: true, async: true, taskId: newTid, message: "已作为新桌面指令提交给后台执行引擎" };
      }
    }
    return { accepted: true, taskId: tid, message: "纠偏指令已实时注入后台任务" };
  }

  if (name === "stop_cua") {
    const reason = String(args.reason || "voice_stop");
    actions.onAbortTask(reason);
    return { accepted: true, message: "已立即下发急停信号" };
  }

  if (name === "confirm_cua") {
    const confirmId = String(args.confirmId || state.pendingConfirmId || "");
    const approved = Boolean(args.approved);
    if (confirmId) {
      actions.onConfirmDecision(confirmId, approved);
      state.pendingConfirmId = null;
      return { accepted: true, confirmId, approved };
    }
    return { accepted: false, error: "no_pending_confirm" };
  }

  return { accepted: false, error: `unknown_tool:${name}` };
}
