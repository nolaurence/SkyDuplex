/**
 * 全双工实时语音引擎公共类型定义（统一桥接 `WireCodec` 层）
 */

export type RealtimeSessionState =
  | "disconnected"
  | "connecting"
  | "connected"
  | "error";

export type {
  RealtimePreset,
  WireCodec,
  WireConnectionSpec,
  WireInboundEvent,
  WireLifecycleEvent,
} from "./codecs";
