import { describe, expect, it } from "vitest";
import type { TaskSlotPayload } from "./types";
import { EMPTY_SLOT_LABEL, TASK_TIMER_SLOTS } from "./types";
import { isRunningTask, selectRunningTaskSlots } from "./task-slots";
import {
  buildSlotLabels,
  formatDurationMs,
  parseStartedAtMs,
  taskElapsedMs,
} from "./format";

function running(overrides?: Partial<TaskSlotPayload>): TaskSlotPayload {
  return { status: "running", elapsedSeconds: 10, ...overrides };
}

describe("isRunningTask / selectRunningTaskSlots", () => {
  it("只接受 status === running", () => {
    expect(isRunningTask(running())).toBe(true);
    expect(isRunningTask({ status: "queued" })).toBe(false);
    expect(isRunningTask({ status: "finished" })).toBe(false);
  });

  it("排除 process_gone 失效记录，不清洗其它 slot_note", () => {
    expect(
      isRunningTask(
        running({ slotReleased: true, slotNote: "process_gone" }),
      ),
    ).toBe(false);
    expect(
      isRunningTask(
        running({ slotReleased: true, slotNote: "completed" }),
      ),
    ).toBe(true);
    expect(isRunningTask(running({ slotReleased: false }))).toBe(true);
    expect(isRunningTask(running({ slotReleased: true, slotNote: null }))).toBe(
      true,
    );
  });

  it("最多保留三条真实运行任务", () => {
    const slots = Array.from({ length: 5 }, (_, index) => running({ elapsedSeconds: index }));
    expect(selectRunningTaskSlots(slots)).toHaveLength(TASK_TIMER_SLOTS);
  });

  it("无真实任务时为空", () => {
    expect(selectRunningTaskSlots([])).toEqual([]);
    expect(
      selectRunningTaskSlots([
        running({ slotReleased: true, slotNote: "process_gone" }),
        { status: "queued" },
      ]),
    ).toEqual([]);
  });
});

describe("parseStartedAtMs / taskElapsedMs", () => {
  it("解析 ISO 时间，非法值返回 null", () => {
    expect(parseStartedAtMs("2026-08-07T04:52:20.526165+00:00")).toBe(
      Date.parse("2026-08-07T04:52:20.526165+00:00"),
    );
    expect(parseStartedAtMs("not-a-time")).toBeNull();
    expect(parseStartedAtMs("")).toBeNull();
    expect(parseStartedAtMs(null)).toBeNull();
    expect(parseStartedAtMs(undefined)).toBeNull();
  });

  it("优先使用 started_at 本地计算", () => {
    const slot = running({
      startedAt: "2026-08-07T04:52:20+00:00",
      elapsedSeconds: 999,
    });
    const nowMs = Date.parse("2026-08-07T04:52:50+00:00");
    expect(taskElapsedMs(slot, nowMs, nowMs - 2000)).toBe(30_000);
  });

  it("缺少 started_at 时以 elapsed_seconds 为锚点每秒推进", () => {
    const slot = running({ startedAt: null, elapsedSeconds: 10 });
    expect(taskElapsedMs(slot, 5_000, 1_000)).toBe(14_000);
    expect(taskElapsedMs(slot, 6_000, 1_000)).toBe(15_000);
  });

  it("两种时长都缺失时返回 null，不伪造", () => {
    expect(taskElapsedMs({ status: "running" }, 1_000, 1_000)).toBeNull();
    expect(
      taskElapsedMs(
        { status: "running", startedAt: null, elapsedSeconds: -1 },
        1_000,
        1_000,
      ),
    ).toBeNull();
  });
});

describe("formatDurationMs", () => {
  it("格式化 MM:SS 与 H:MM:SS", () => {
    expect(formatDurationMs(0)).toBe("00:00");
    expect(formatDurationMs(18_000)).toBe("00:18");
    expect(formatDurationMs(90_000)).toBe("01:30");
    expect(formatDurationMs(3_661_000)).toBe("1:01:01");
  });

  it("无效时长用空槽占位", () => {
    expect(formatDurationMs(null)).toBe(EMPTY_SLOT_LABEL);
    expect(formatDurationMs(Number.NaN)).toBe(EMPTY_SLOT_LABEL);
    expect(formatDurationMs(-1)).toBe(EMPTY_SLOT_LABEL);
    expect(formatDurationMs(Number.POSITIVE_INFINITY)).toBe(EMPTY_SLOT_LABEL);
  });
});

describe("buildSlotLabels", () => {
  it("三条真实任务显示三条时长", () => {
    const labels = buildSlotLabels(
      [running({ elapsedSeconds: 18 }), running({ elapsedSeconds: 90 }), running({ elapsedSeconds: 120 })],
      0,
      0,
    );
    expect(labels).toEqual(["00:18", "01:30", "02:00"]);
  });

  it("真实任务不足三条时用 --:-- 占位", () => {
    const labels = buildSlotLabels([running({ elapsedSeconds: 18 })], 0, 0);
    expect(labels).toEqual(["00:18", EMPTY_SLOT_LABEL, EMPTY_SLOT_LABEL]);
  });

  it("只有失效记录时同样生成固定三槽占位（组件层负责隐藏）", () => {
    const labels = buildSlotLabels(
      [running({ slotReleased: true, slotNote: "process_gone" })],
      0,
      0,
    );
    expect(labels).toEqual([
      EMPTY_SLOT_LABEL,
      EMPTY_SLOT_LABEL,
      EMPTY_SLOT_LABEL,
    ]);
  });
});
