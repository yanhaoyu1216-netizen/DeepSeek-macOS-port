import { FINISH_DURATION_MS, type PetState, type StatusEvent } from "./types";

/**
 * 首轮状态未知时进入断线态：绝不把“未知”误报为“没有任务”。
 */
export const INITIAL_STATE: PetState = {
  kind: "disconnected",
  reason: "unavailable",
};

/**
 * 工作负载结构合法性：任务名必须是字符串或缺失；开始时间必须是有限数值
 * 或缺失。未知字段一律不进入 PetState，避免把 null/字符串/Infinity 当真实
 * 时长展示。
 */
function isWorkingPayloadStructurallyValid(snapshot: {
  taskName?: unknown;
  startedAtMs?: unknown;
}): boolean {
  return (
    (snapshot.taskName === undefined ||
      typeof snapshot.taskName === "string") &&
    (snapshot.startedAtMs === undefined ||
      (typeof snapshot.startedAtMs === "number" &&
        Number.isFinite(snapshot.startedAtMs)))
  );
}

/**
 * 纯函数状态机。
 *
 * active=true                         -> working
 * working + active=false              -> finishing（4 秒）
 * finishing + 4 秒内 active=true      -> working
 * finishing + 4 秒结束                -> resting
 * 非 working + active=false           -> resting
 * 超时 / is_available=false / 非法数据 -> disconnected
 * 任意状态 + 下一次有效 active=true    -> working
 * 任意状态 + 下一次有效 active=false   -> resting（working 除外，先 finishing）
 */
export function reducePetState(state: PetState, event: StatusEvent): PetState {
  const nowMs = event.nowMs ?? Date.now();

  switch (event.type) {
    case "status": {
      const snapshot = event.snapshot;

      if (snapshot.kind === "disconnected") {
        return {
          kind: "disconnected",
          reason: snapshot.reason ?? "invalid",
        };
      }

      if (snapshot.kind === "working") {
        // 白名单：只有显式 hasProcessPid=true 才允许真实 PID 路径。
        if (snapshot.hasProcessPid === true) {
          if (
            !isWorkingPayloadStructurallyValid(snapshot) ||
            typeof snapshot.pid !== "number" ||
            !Number.isInteger(snapshot.pid) ||
            snapshot.pid <= 0
          ) {
            return { kind: "disconnected", reason: "invalid" };
          }
          return {
            kind: "working",
            hasProcessPid: true,
            pid: snapshot.pid,
            taskName: snapshot.taskName,
            startedAtMs: snapshot.startedAtMs,
          };
        }
        // 统一状态源明确无进程 PID：负载结构合法且不得携带任何 pid。
        if (snapshot.hasProcessPid === false) {
          if (
            !isWorkingPayloadStructurallyValid(snapshot) ||
            snapshot.pid !== undefined
          ) {
            return { kind: "disconnected", reason: "invalid" };
          }
          return {
            kind: "working",
            hasProcessPid: false,
            taskName: snapshot.taskName,
            startedAtMs: snapshot.startedAtMs,
          };
        }
        // 缺少标记或标记不是布尔值：视为不可识别数据。
        return { kind: "disconnected", reason: "invalid" };
      }

      // resting
      if (state.kind === "working") {
        return { kind: "finishing", endedAtMs: nowMs };
      }
      if (state.kind === "finishing") {
        // 收尾期内重复的 resting 不清零原定时器。
        return state;
      }
      return { kind: "resting" };
    }

    case "finish-timeout": {
      if (
        state.kind === "finishing" &&
        nowMs - state.endedAtMs >= FINISH_DURATION_MS
      ) {
        return { kind: "resting" };
      }
      return state;
    }
  }
}
