import { describe, expect, it } from "vitest";
import {
  DOUBLE_CLICK_MS,
  DRAG_THRESHOLD_PX,
  LONG_PRESS_MS,
  initialGestureState,
  reduceGesture,
  type GestureInput,
  type GestureState,
} from "./pointer-gesture";

function press(
  state: GestureState,
  x = 10,
  y = 10,
  time = 1000,
): GestureState {
  return reduceGesture(state, {
    kind: "down",
    x,
    y,
    time,
  }).state;
}

function move(
  state: GestureState,
  x: number,
  y: number,
  time: number,
) {
  return reduceGesture(state, { kind: "move", x, y, time });
}

function release(state: GestureState, x: number, y: number, time: number) {
  return reduceGesture(state, { kind: "up", x, y, time });
}

describe("reduceGesture 双击", () => {
  it("第一次轻按只等待第二次点击", () => {
    const state = press(initialGestureState());
    const result = release(state, 10, 10, 1000 + 200);
    expect(result.decision).toEqual({ kind: "none" });
    expect(result.state.phase).toBe("idle");
    expect(result.state.lastTapAt).toBe(1200);
  });

  it("两次快速轻按 -> 检查并按需打开 Monitor", () => {
    const first = release(press(initialGestureState()), 10, 10, 1200);
    const second = press(first.state, 10, 10, 1300);
    const result = release(second, 10 + DRAG_THRESHOLD_PX, 10, 1450);
    expect(result.decision).toEqual({ kind: "open-monitor" });
  });

  it("超过双击窗口的两次轻按不打开 Monitor", () => {
    const first = release(press(initialGestureState()), 10, 10, 1200);
    const second = press(first.state, 10, 10, 1200 + DOUBLE_CLICK_MS + 1);
    const result = release(second, 10, 10, 1200 + DOUBLE_CLICK_MS + 100);
    expect(result.decision).toEqual({ kind: "none" });
  });

  it("按住超过 350ms 且未移动 -> 不打开 Monitor 也不拖动", () => {
    const state = press(initialGestureState());
    const afterHold = move(state, 10, 10, 1000 + LONG_PRESS_MS + 100);
    expect(afterHold.decision).toEqual({ kind: "none" });
    const result = release(afterHold.state, 10, 10, 1000 + LONG_PRESS_MS + 200);
    expect(result.decision).toEqual({ kind: "none" });
  });
});

describe("reduceGesture 拖动", () => {
  it("350ms 内移动超过 5px 立即开始原生拖动", () => {
    const state = press(initialGestureState());
    const result = move(
      state,
      10 + DRAG_THRESHOLD_PX + 1,
      10,
      1000 + 50,
    );
    expect(result.decision).toEqual({ kind: "start-drag" });
    expect(result.state.phase).toBe("dragging");

    const afterRelease = release(result.state, 12, 12, 1000 + 300);
    expect(afterRelease.decision).toEqual({ kind: "none" });
    expect(afterRelease.state.phase).toBe("idle");
  });

  it("按住 350ms 后继续移动也能原生拖动", () => {
    const state = press(initialGestureState());
    const afterHold = move(
      state,
      10 + DRAG_THRESHOLD_PX + 1,
      10,
      1000 + LONG_PRESS_MS,
    );
    expect(afterHold.decision).toEqual({ kind: "start-drag" });
  });

  it("拖动开始后移动事件不再产生决策", () => {
    const state = press(initialGestureState());
    const dragged = move(state, 20, 20, 1000 + LONG_PRESS_MS);
    expect(dragged.decision).toEqual({ kind: "start-drag" });
    const again = move(dragged.state, 50, 50, 1000 + 200);
    expect(again.decision).toEqual({ kind: "none" });
  });
});

describe("reduceGesture 取消与锁定边界", () => {
  it("cancel 立即回到 idle 且不产生决策", () => {
    const state = press(initialGestureState());
    const result = reduceGesture(state, { kind: "cancel" });
    expect(result.decision).toEqual({ kind: "none" });
    expect(result.state.phase).toBe("idle");
  });

  it("非 idle 时 down 被忽略", () => {
    const state = press(initialGestureState());
    const ignored = reduceGesture(state, {
      kind: "down",
      x: 0,
      y: 0,
      time: 1,
    } satisfies GestureInput);
    expect(ignored.state).toBe(state);
    expect(ignored.decision).toEqual({ kind: "none" });
  });

  it("锁定时钩子直接不派发手势事件（状态保持 idle）", () => {
    // 钩子层的 enabled=false 不调用 reduceGesture；这里验证 idle 输入被安全忽略。
    const result = reduceGesture(initialGestureState(), { kind: "cancel" });
    expect(result.state.phase).toBe("idle");
  });
});
