/**
 * 指针手势仲裁（纯函数，便于单元测试）。
 *
 * 规则（与架构 7.1 一致）：
 * - 两次 350 ms 内的轻按组成双击，才检查并按需打开 Monitor；
 * - 任意时刻移动超过 5 px -> 立即进入原生拖动；
 * - 拖动开始后不再触发短按。
 */

export const LONG_PRESS_MS = 350;
export const DRAG_THRESHOLD_PX = 5;
export const DOUBLE_CLICK_MS = 350;

export type GestureDecision =
  | { kind: "none" }
  | { kind: "open-monitor" }
  | { kind: "start-drag" };

export interface GestureState {
  phase: "idle" | "pending" | "dragging" | "cancelled";
  startX: number;
  startY: number;
  startAt: number;
  shortPressCancelled: boolean;
  lastTapAt: number | null;
}

export type GestureInput =
  | { kind: "down"; x: number; y: number; time: number }
  | { kind: "move"; x: number; y: number; time: number }
  | { kind: "up"; x: number; y: number; time: number }
  | { kind: "cancel" };

export interface GestureTransition {
  state: GestureState;
  decision: GestureDecision;
}

export function initialGestureState(): GestureState {
  return {
    phase: "idle",
    startX: 0,
    startY: 0,
    startAt: 0,
    shortPressCancelled: false,
    lastTapAt: null,
  };
}

export function reduceGesture(
  state: GestureState,
  input: GestureInput,
): GestureTransition {
  switch (input.kind) {
    case "down": {
      if (state.phase !== "idle") {
        return { state, decision: { kind: "none" } };
      }
      return {
        state: {
          phase: "pending",
          startX: input.x,
          startY: input.y,
          startAt: input.time,
          shortPressCancelled: false,
          lastTapAt: state.lastTapAt,
        },
        decision: { kind: "none" },
      };
    }
    case "move": {
      if (state.phase !== "pending") {
        return { state, decision: { kind: "none" } };
      }
      const dx = input.x - state.startX;
      const dy = input.y - state.startY;
      const distance = Math.hypot(dx, dy);
      const beyondThreshold = distance > DRAG_THRESHOLD_PX;
      if (beyondThreshold) {
        return {
          state: { ...state, phase: "dragging" },
          decision: { kind: "start-drag" },
        };
      }
      return { state, decision: { kind: "none" } };
    }
    case "up": {
      if (state.phase !== "pending") {
        return { state: initialGestureState(), decision: { kind: "none" } };
      }
      const dx = input.x - state.startX;
      const dy = input.y - state.startY;
      const distance = Math.hypot(dx, dy);
      const quickRelease = input.time - state.startAt < LONG_PRESS_MS;
      if (
        quickRelease &&
        distance <= DRAG_THRESHOLD_PX &&
        !state.shortPressCancelled
      ) {
        const isDoubleClick =
          state.lastTapAt !== null &&
          input.time - state.lastTapAt <= DOUBLE_CLICK_MS;
        return {
          state: {
            ...initialGestureState(),
            lastTapAt: isDoubleClick ? null : input.time,
          },
          decision: isDoubleClick
            ? { kind: "open-monitor" }
            : { kind: "none" },
        };
      }
      return { state: initialGestureState(), decision: { kind: "none" } };
    }
    case "cancel":
      return { state: initialGestureState(), decision: { kind: "none" } };
  }
}
