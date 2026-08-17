import { useEffect, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import {
  TASK_TIMER_POLL_INTERVAL_MS,
  TASK_TIMER_TICK_MS,
  type TaskSlotPayload,
} from "./types";

export interface TaskTimerSnapshot {
  slots: TaskSlotPayload[];
  fetchedAtMs: number;
  nowMs: number;
}

/**
 * 约 2 秒轮询一次任务接口；失败/异常时清空数据（计时条隐藏），不转成虚假状态。
 * StrictMode 下 cleanup 会取消进行中的请求结果写入并清理所有定时器。
 */
export function useTaskTimer(): TaskTimerSnapshot {
  const [snapshot, setSnapshot] = useState<TaskTimerSnapshot>(() => ({
    slots: [],
    fetchedAtMs: Date.now(),
    nowMs: Date.now(),
  }));

  useEffect(() => {
    let disposed = false;
    let timer: number | undefined;
    let inFlight = false;

    const poll = async () => {
      if (inFlight) {
        return;
      }
      inFlight = true;
      try {
        const slots = await invoke<TaskSlotPayload[]>("task_slots");
        if (!disposed) {
          setSnapshot((prev) => ({ ...prev, slots, fetchedAtMs: Date.now() }));
        }
      } catch {
        if (!disposed) {
          setSnapshot((prev) => ({ ...prev, slots: [], fetchedAtMs: Date.now() }));
        }
      } finally {
        inFlight = false;
        if (!disposed) {
          timer = window.setTimeout(() => {
            void poll();
          }, TASK_TIMER_POLL_INTERVAL_MS);
        }
      }
    };

    void poll();

    return () => {
      disposed = true;
      if (timer !== undefined) {
        window.clearTimeout(timer);
      }
    };
  }, []);

  useEffect(() => {
    const tick = window.setInterval(() => {
      setSnapshot((prev) => ({ ...prev, nowMs: Date.now() }));
    }, TASK_TIMER_TICK_MS);
    return () => window.clearInterval(tick);
  }, []);

  return snapshot;
}
