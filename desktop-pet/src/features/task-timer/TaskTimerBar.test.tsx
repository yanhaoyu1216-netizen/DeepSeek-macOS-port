import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { TaskTimerBar } from "./TaskTimerBar";
import type { TaskSlotPayload } from "./types";
import { EMPTY_SLOT_LABEL } from "./types";

function running(overrides?: Partial<TaskSlotPayload>): TaskSlotPayload {
  return { status: "running", elapsedSeconds: 18, ...overrides };
}

describe("TaskTimerBar", () => {
  it("无真实任务时不渲染", () => {
    expect(
      renderToStaticMarkup(
        <TaskTimerBar slots={[]} nowMs={0} fetchedAtMs={0} />,
      ),
    ).toBe("");
    expect(
      renderToStaticMarkup(
        <TaskTimerBar
          slots={[running({ slotReleased: true, slotNote: "process_gone" })]}
          nowMs={0}
          fetchedAtMs={0}
        />,
      ),
    ).toBe("");
  });

  it("固定渲染三个槽，真实任务不足时占位", () => {
    const markup = renderToStaticMarkup(
      <TaskTimerBar
        slots={[running({ elapsedSeconds: 18 })]}
        nowMs={0}
        fetchedAtMs={0}
      />,
    );
    const slots = markup.match(/class="task-timer-slot"/g) ?? [];
    expect(slots).toHaveLength(3);
    expect(markup).toContain("00:18");
    expect(markup.match(new RegExp(EMPTY_SLOT_LABEL, "g"))).toHaveLength(2);
  });

  it("三条真实任务各显示一条时长且无占位", () => {
    const markup = renderToStaticMarkup(
      <TaskTimerBar
        slots={[
          running({ elapsedSeconds: 18 }),
          running({ elapsedSeconds: 90 }),
          running({ elapsedSeconds: 120 }),
        ]}
        nowMs={0}
        fetchedAtMs={0}
      />,
    );
    expect(markup).toContain("00:18");
    expect(markup).toContain("01:30");
    expect(markup).toContain("02:00");
    expect(markup).not.toContain(EMPTY_SLOT_LABEL);
  });

  it("计时条是纯展示容器，不含按钮或指针事件处理器", () => {
    const markup = renderToStaticMarkup(
      <TaskTimerBar
        slots={[running({ elapsedSeconds: 18 })]}
        nowMs={0}
        fetchedAtMs={0}
      />,
    );
    expect(markup).toContain('class="task-timer-bar"');
    expect(markup).not.toContain("<button");
    expect(markup).not.toContain("onPointer");
    expect(markup).not.toContain("onClick");
  });

  it("计时槽保留完整长文本供辅助技术读取，不在 DOM 提前截断", () => {
    const markup = renderToStaticMarkup(
      <TaskTimerBar
        slots={[
          running({ elapsedSeconds: 3725 }),
          running({ elapsedSeconds: 18 }),
        ]}
        nowMs={0}
        fetchedAtMs={0}
      />,
    );
    expect(markup).toContain("1:02:05");
    expect(markup).toContain("00:18");
    expect(markup).toContain('role="timer"');
    expect(markup).toContain('aria-label="并行任务计时"');
    expect(markup).not.toContain("aria-hidden");
  });
});
