/**
 * 前端状态机类型。
 *
 * 时间戳统一使用自 Unix 纪元起的毫秒数（number），避免字符串比较歧义。
 * 字段缺失时不得伪造：taskName/startedAtMs 均为可选。
 */

export type DisconnectReason = "timeout" | "unavailable" | "invalid";

export type PetState =
  | {
      kind: "working";
      hasProcessPid: true;
      pid: number;
      taskName?: string;
      startedAtMs?: number;
    }
  | {
      kind: "working";
      hasProcessPid: false;
      pid?: never;
      taskName?: string;
      startedAtMs?: number;
    }
  | { kind: "finishing"; endedAtMs: number }
  | { kind: "resting" }
  | { kind: "disconnected"; reason: DisconnectReason };

/** Rust 轮询器经事件/命令发送给前端的过滤后快照。 */
export interface WorkerStatusSnapshot {
  kind: "working" | "resting" | "disconnected";
  reason?: DisconnectReason;
  /**
   * 跨 Rust -> TS 白名单标记，仅工作态携带：
   * true 时 pid 必须是正整数；false 时不得携带 pid；缺失即非法。
   */
  hasProcessPid?: boolean;
  pid?: number;
  taskName?: string;
  startedAtMs?: number;
  elapsedMs?: number;
}

export type StatusEvent =
  | { type: "status"; snapshot: WorkerStatusSnapshot; nowMs?: number }
  | { type: "finish-timeout"; nowMs?: number };

/** 收尾期固定 4 秒（架构允许后续配置为 3–5 秒）。 */
export const FINISH_DURATION_MS = 4000;
