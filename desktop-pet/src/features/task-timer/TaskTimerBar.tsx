import { EMPTY_SLOT_LABEL, type TaskSlotPayload } from "./types";
import { hasRunningTasks } from "./task-slots";
import { buildSlotLabels } from "./format";

interface TaskTimerBarProps {
  slots: TaskSlotPayload[];
  nowMs: number;
  fetchedAtMs: number;
}

/** 鲸鱼娘主体正下方的三槽终端计时条；纯展示，不接收指针事件。 */
export function TaskTimerBar({ slots, nowMs, fetchedAtMs }: TaskTimerBarProps) {
  if (!hasRunningTasks(slots)) {
    return null;
  }
  const labels = buildSlotLabels(slots, nowMs, fetchedAtMs);
  return (
    <div className="task-timer-bar" role="timer" aria-label="并行任务计时">
      {labels.map((label, index) => (
        <span
          key={index}
          className="task-timer-slot"
          data-empty={label === EMPTY_SLOT_LABEL}
        >
          {label}
        </span>
      ))}
    </div>
  );
}
