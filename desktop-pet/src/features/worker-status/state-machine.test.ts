import { describe, expect, it } from "vitest";
import {
  INITIAL_STATE,
  reducePetState,
} from "./state-machine";
import { FINISH_DURATION_MS } from "./types";
import type { PetState, WorkerStatusSnapshot } from "./types";

const workingSnapshot: WorkerStatusSnapshot = {
  kind: "working",
  hasProcessPid: true,
  pid: 42,
  taskName: "推理任务",
  startedAtMs: 1_000,
};

const restingSnapshot: WorkerStatusSnapshot = { kind: "resting" };

const workingState: PetState = {
  kind: "working",
  hasProcessPid: true,
  pid: 42,
  taskName: "推理任务",
  startedAtMs: 1_000,
};

const unifiedNoPidSnapshot: WorkerStatusSnapshot = {
  kind: "working",
  hasProcessPid: false,
  taskName: "统一任务",
};

describe("reducePetState", () => {
  it("初始状态为断线（未知不冒充休息）", () => {
    expect(INITIAL_STATE).toEqual({
      kind: "disconnected",
      reason: "unavailable",
    });
  });

  it("任意状态 + 有效工作态 -> working", () => {
    for (const from of [
      INITIAL_STATE,
      { kind: "resting" } as const,
      { kind: "disconnected", reason: "invalid" } as const,
      { kind: "finishing", endedAtMs: 100 } as const,
      workingState,
    ]) {
      expect(reducePetState(from, { type: "status", snapshot: workingSnapshot, nowMs: 5_000 })).toEqual({
        kind: "working",
        hasProcessPid: true,
        pid: 42,
        taskName: "推理任务",
        startedAtMs: 1_000,
      });
    }
  });

  it("working + active=false -> finishing（4 秒收尾期）", () => {
    const next = reducePetState(workingState, {
      type: "status",
      snapshot: restingSnapshot,
      nowMs: 8_000,
    });
    expect(next).toEqual({ kind: "finishing", endedAtMs: 8_000 });
  });

  it("finishing 收尾期内 active=true -> 立即回到 working", () => {
    const finishing: PetState = { kind: "finishing", endedAtMs: 8_000 };
    const next = reducePetState(finishing, {
      type: "status",
      snapshot: workingSnapshot,
      nowMs: 9_000,
    });
    expect(next.kind).toBe("working");
    expect(next).toMatchObject({
      hasProcessPid: true,
      pid: 42,
      taskName: "推理任务",
    });
  });

  it("统一任务无 PID（显式标记）-> working，不伪造 PID", () => {
    const next = reducePetState(INITIAL_STATE, {
      type: "status",
      snapshot: unifiedNoPidSnapshot,
      nowMs: 1,
    });
    expect(next).toEqual({
      kind: "working",
      hasProcessPid: false,
      taskName: "统一任务",
    });
    expect(next).not.toHaveProperty("pid");
  });

  it("统一无 PID 工作态可展示可选开始时间，但不伪造运行时长", () => {
    const next = reducePetState(INITIAL_STATE, {
      type: "status",
      snapshot: {
        kind: "working",
        hasProcessPid: false,
        taskName: "统一任务",
        startedAtMs: 4_000,
      },
      nowMs: 5_000,
    });
    expect(next).toEqual({
      kind: "working",
      hasProcessPid: false,
      taskName: "统一任务",
      startedAtMs: 4_000,
    });
    expect(next).not.toHaveProperty("pid");
  });

  it("统一无 PID 工作态同样进入 finishing，收尾期重新工作不回归", () => {
    const working = reducePetState(INITIAL_STATE, {
      type: "status",
      snapshot: unifiedNoPidSnapshot,
      nowMs: 1,
    });
    expect(working.kind).toBe("working");

    const finishing = reducePetState(working, {
      type: "status",
      snapshot: restingSnapshot,
      nowMs: 2,
    });
    expect(finishing).toEqual({ kind: "finishing", endedAtMs: 2 });

    const reworking = reducePetState(finishing, {
      type: "status",
      snapshot: unifiedNoPidSnapshot,
      nowMs: 3,
    });
    expect(reworking).toEqual({
      kind: "working",
      hasProcessPid: false,
      taskName: "统一任务",
    });

    const resting = reducePetState(reworking, {
      type: "status",
      snapshot: restingSnapshot,
      nowMs: 4,
    });
    expect(resting.kind).toBe("finishing");
    expect(
      reducePetState(resting, {
        type: "finish-timeout",
        nowMs: 4 + FINISH_DURATION_MS,
      }),
    ).toEqual({ kind: "resting" });
  });

  it("finishing 内重复 resting 不清零原结束时刻", () => {
    const finishing: PetState = { kind: "finishing", endedAtMs: 8_000 };
    const next = reducePetState(finishing, {
      type: "status",
      snapshot: restingSnapshot,
      nowMs: 9_500,
    });
    expect(next).toEqual({ kind: "finishing", endedAtMs: 8_000 });
  });

  it("finishing 满 4 秒后超时事件 -> resting", () => {
    const finishing: PetState = { kind: "finishing", endedAtMs: 8_000 };
    const notYet = reducePetState(finishing, {
      type: "finish-timeout",
      nowMs: 8_000 + FINISH_DURATION_MS - 1,
    });
    expect(notYet.kind).toBe("finishing");

    const due = reducePetState(finishing, {
      type: "finish-timeout",
      nowMs: 8_000 + FINISH_DURATION_MS,
    });
    expect(due).toEqual({ kind: "resting" });
  });

  it("非 working + active=false -> resting", () => {
    expect(
      reducePetState({ kind: "resting" }, { type: "status", snapshot: restingSnapshot, nowMs: 1 }),
    ).toEqual({ kind: "resting" });
    expect(
      reducePetState(
        { kind: "disconnected", reason: "timeout" },
        { type: "status", snapshot: restingSnapshot, nowMs: 1 },
      ),
    ).toEqual({ kind: "resting" });
  });

  it("任意状态 + 断线快照 -> disconnected（不复用旧状态）", () => {
    for (const from of [workingState, { kind: "resting" } as const, INITIAL_STATE]) {
      const next = reducePetState(from, {
        type: "status",
        snapshot: { kind: "disconnected", reason: "timeout" },
        nowMs: 1,
      });
      expect(next).toEqual({ kind: "disconnected", reason: "timeout" });
    }
  });

  it("缺 reason 的断线快照按 invalid 处理", () => {
    expect(
      reducePetState(INITIAL_STATE, {
        type: "status",
        snapshot: { kind: "disconnected" },
        nowMs: 1,
      }),
    ).toEqual({ kind: "disconnected", reason: "invalid" });
  });

  it("缺标记 / 标记矛盾 / 非法 PID 的工作快照 -> disconnected(invalid)", () => {
    for (const bad of [
      { kind: "working" },
      { kind: "working", pid: 42 },
      { kind: "working", hasProcessPid: true },
      { kind: "working", hasProcessPid: "false" },
      { kind: "working", hasProcessPid: 0 },
      { kind: "working", hasProcessPid: false, pid: 42 },
      { kind: "working", hasProcessPid: false, pid: 0 },
      { kind: "working", hasProcessPid: false, pid: null },
      { kind: "working", pid: 0 },
      { kind: "working", pid: -1 },
      { kind: "working", pid: 1.5 },
      { kind: "working", pid: "42" },
      { kind: "working", hasProcessPid: true, pid: 0 },
      { kind: "working", hasProcessPid: true, pid: -1 },
      { kind: "working", hasProcessPid: true, pid: 1.5 },
      { kind: "working", hasProcessPid: true, pid: "42" },
      { kind: "working", hasProcessPid: true, pid: 42, taskName: 42 },
      { kind: "working", hasProcessPid: true, pid: 42, startedAtMs: "1" },
      {
        kind: "working",
        hasProcessPid: true,
        pid: 42,
        startedAtMs: Number.POSITIVE_INFINITY,
      },
    ] as unknown as WorkerStatusSnapshot[]) {
      expect(
        reducePetState({ kind: "resting" }, { type: "status", snapshot: bad, nowMs: 1 }),
      ).toEqual({ kind: "disconnected", reason: "invalid" });
    }
  });

  it("finish-timeout 对非 finishing 状态无副作用", () => {
    for (const from of [
      workingState,
      { kind: "resting" } as const,
      INITIAL_STATE,
    ]) {
      expect(
        reducePetState(from, { type: "finish-timeout", nowMs: 99_999 }),
      ).toBe(from);
    }
  });
});
