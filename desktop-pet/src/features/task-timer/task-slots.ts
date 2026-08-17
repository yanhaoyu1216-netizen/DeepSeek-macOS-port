import { TASK_TIMER_SLOTS, type TaskSlotPayload } from "./types";

/**
 * 只接受真正仍在运行的任务：
 * - status 必须为 "running"；
 * - 排除 Monitor 已标记失效的记录（slot_released === true 且 slot_note === "process_gone"）。
 */
export function isRunningTask(slot: TaskSlotPayload): boolean {
  if (slot.status !== "running") {
    return false;
  }
  if (slot.slotReleased === true && slot.slotNote === "process_gone") {
    return false;
  }
  return true;
}

/** 过滤后最多取 3 条；不足 3 条时由渲染层用 --:-- 占位。 */
export function selectRunningTaskSlots(
  slots: TaskSlotPayload[],
): TaskSlotPayload[] {
  return slots.filter(isRunningTask).slice(0, TASK_TIMER_SLOTS);
}

/** 没有真实运行任务时整个计时条不渲染。 */
export function hasRunningTasks(slots: TaskSlotPayload[]): boolean {
  return selectRunningTaskSlots(slots).length > 0;
}
