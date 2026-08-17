import { describe, expect, it } from "vitest";
import {
  FALLBACK_TASK_NAME,
  FINISHING_SUMMARY,
  describeState,
  formatElapsed,
  formatTaskName,
} from "./display";

describe("formatTaskName", () => {
  it("缺失任务名显示固定兜底文案，不猜测名称", () => {
    expect(formatTaskName()).toBe(FALLBACK_TASK_NAME);
    expect(formatTaskName("")).toBe(FALLBACK_TASK_NAME);
    expect(formatTaskName("   \t ")).toBe(FALLBACK_TASK_NAME);
  });

  it("清理控制字符并归一化空白", () => {
    expect(formatTaskName("a\u{0000}b\u{0007}c")).toBe("abc");
    expect(formatTaskName("  a\t b\n\n c  ")).toBe("a b c");
  });

  it("60 字符截断并带省略号", () => {
    const long = "字".repeat(70);
    const out = formatTaskName(long);
    expect([...out].length).toBe(60);
    expect(out.endsWith("…")).toBe(true);
    expect(out.replace("…", "").length).toBe(59);
  });
});

describe("formatElapsed", () => {
  it("缺失或非法时长返回 null", () => {
    expect(formatElapsed()).toBeNull();
    expect(formatElapsed(Number.NaN)).toBeNull();
    expect(formatElapsed(-1)).toBeNull();
    expect(formatElapsed(Number.POSITIVE_INFINITY)).toBeNull();
  });

  it("格式化 H:MM:SS / MM:SS", () => {
    expect(formatElapsed(0)).toBe("00:00");
    expect(formatElapsed(90_000)).toBe("01:30");
    expect(formatElapsed(3_661_000)).toBe("1:01:01");
  });
});

describe("describeState", () => {
  it("工作态缺失运行时长时不展示假时长", () => {
    const text = describeState(
      { kind: "working", hasProcessPid: true, pid: 1, taskName: "任务" },
      5_000,
    );
    expect(text).toBe("状态：工作 · 任务");
  });

  it("工作态带开始时间时展示真实运行时长", () => {
    const text = describeState(
      {
        kind: "working",
        hasProcessPid: true,
        pid: 1,
        taskName: "任务",
        startedAtMs: 4_000,
      },
      6_000,
    );
    expect(text).toBe("状态：工作 · 任务 · 运行时长 00:02");
  });

  it("统一无 PID 工作态展示任务名且不伪造运行时长", () => {
    const text = describeState(
      { kind: "working", hasProcessPid: false, taskName: "统一任务" },
      5_000,
    );
    expect(text).toBe("状态：工作 · 统一任务");
  });

  it("缺失任务名时使用兜底文案且不出现空名称", () => {
    const text = describeState(
      { kind: "working", hasProcessPid: true, pid: 1 },
      5_000,
    );
    expect(text).toContain(FALLBACK_TASK_NAME);
    expect(text).not.toContain("undefined");
  });

  it("收尾期、休息、断线文案", () => {
    expect(
      describeState({ kind: "finishing", endedAtMs: 1 }, 2),
    ).toBe(FINISHING_SUMMARY);
    expect(describeState({ kind: "resting" })).toBe("状态：休息");
    expect(
      describeState({ kind: "disconnected", reason: "timeout" }),
    ).toBe("状态：断线");
  });
});
