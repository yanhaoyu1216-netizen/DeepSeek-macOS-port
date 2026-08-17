/** 并行任务计时条固定为 3 个槽。 */
export const TASK_TIMER_SLOTS = 3;

/** 轮询 /api/tasks 的最小合理频率（约 2 秒）。 */
export const TASK_TIMER_POLL_INTERVAL_MS = 2000;

/** 本地计时刷新频率（每秒）。 */
export const TASK_TIMER_TICK_MS = 1000;

/** 空槽占位文本。 */
export const EMPTY_SLOT_LABEL = "--:--";

/**
 * Rust 侧裁剪后的单槽数据：只含计时所需字段。
 * 不含 run_id、任务名、thread 标题、模型、费用或密钥。
 */
export interface TaskSlotPayload {
  status: string;
  startedAt?: string | null;
  elapsedSeconds?: number | null;
  slotReleased?: boolean | null;
  slotNote?: string | null;
}
