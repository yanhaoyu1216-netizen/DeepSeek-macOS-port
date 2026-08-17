import type { PetState } from "./types";

export const FALLBACK_TASK_NAME = "DeepSeek Worker 正在执行任务";
export const FINISHING_SUMMARY = "任务已结束，正在收尾";

/**
 * 展示层防御：控制字符移除、空白归一化、60 字符截断（含省略号）。
 * Rust 侧已做同样处理，这里是防止异常路径把原文直接渲染进 DOM。
 */
export function formatTaskName(taskName?: string): string {
  if (!taskName) {
    return FALLBACK_TASK_NAME;
  }
  const cleaned = [...taskName]
    .filter((ch) => !/\p{C}/u.test(ch))
    .join("")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) {
    return FALLBACK_TASK_NAME;
  }
  const chars = [...cleaned];
  if (chars.length <= 60) {
    return chars.join("");
  }
  return [...chars.slice(0, 59), "…"].join("");
}

/** 缺失或非法时长返回 null，UI 不得展示假数据。 */
export function formatElapsed(elapsedMs?: number): string | null {
  if (
    elapsedMs === undefined ||
    !Number.isFinite(elapsedMs) ||
    elapsedMs < 0
  ) {
    return null;
  }
  const totalSeconds = Math.floor(elapsedMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

export function describeState(state: PetState, nowMs = Date.now()): string {
  switch (state.kind) {
    case "working": {
      const runtime =
        state.startedAtMs === undefined
          ? null
          : formatElapsed(nowMs - state.startedAtMs);
      const base = `状态：工作 · ${formatTaskName(state.taskName)}`;
      return runtime === null ? base : `${base} · 运行时长 ${runtime}`;
    }
    case "finishing":
      return FINISHING_SUMMARY;
    case "resting":
      return "状态：休息";
    case "disconnected":
      return "状态：断线";
  }
}
