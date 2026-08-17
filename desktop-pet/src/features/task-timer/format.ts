import { EMPTY_SLOT_LABEL, TASK_TIMER_SLOTS, type TaskSlotPayload } from "./types";
import { selectRunningTaskSlots } from "./task-slots";

export function parseStartedAtMs(startedAt: string | null | undefined): number | null {
  if (!startedAt) {
    return null;
  }
  const parsed = Date.parse(startedAt);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * 本地计算时长：优先用 started_at；否则以本轮 elapsed_seconds 为锚点，
 * 加上自抓取以来的墙钟时间，保证每秒跳动且不被旧卡片冻结。
 */
export function taskElapsedMs(
  slot: TaskSlotPayload,
  nowMs: number,
  fetchedAtMs: number,
): number | null {
  const startedAtMs = parseStartedAtMs(slot.startedAt);
  if (startedAtMs !== null) {
    return Math.max(0, nowMs - startedAtMs);
  }
  const elapsedSeconds = slot.elapsedSeconds;
  if (
    typeof elapsedSeconds !== "number" ||
    !Number.isFinite(elapsedSeconds) ||
    elapsedSeconds < 0
  ) {
    return null;
  }
  return Math.max(0, elapsedSeconds * 1000 + (nowMs - fetchedAtMs));
}

/** 终端风格时长：MM:SS；超过 1 小时为 H:MM:SS；无效数据用 --:-- 占位，不伪造。 */
export function formatDurationMs(elapsedMs: number | null): string {
  if (
    elapsedMs === null ||
    !Number.isFinite(elapsedMs) ||
    elapsedMs < 0
  ) {
    return EMPTY_SLOT_LABEL;
  }
  const totalSeconds = Math.floor(elapsedMs / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

/** 生成固定 3 槽的标签：真实任务在前，空槽用 --:-- 占位。 */
export function buildSlotLabels(
  slots: TaskSlotPayload[],
  nowMs: number,
  fetchedAtMs: number,
): string[] {
  const labels = selectRunningTaskSlots(slots).map((slot) =>
    formatDurationMs(taskElapsedMs(slot, nowMs, fetchedAtMs)),
  );
  while (labels.length < TASK_TIMER_SLOTS) {
    labels.push(EMPTY_SLOT_LABEL);
  }
  return labels;
}
