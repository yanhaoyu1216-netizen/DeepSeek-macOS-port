import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("../assets/pet/pet-working.png", () => ({
  default: "/pet-working.png",
}));
vi.mock("../assets/pet/pet-resting.png", () => ({
  default: "/pet-resting.png",
}));
vi.mock("../assets/pet/pet-disconnected.png", () => ({
  default: "/pet-disconnected.png",
}));
vi.mock("../assets/pet/sleep-z.png", () => ({ default: "/sleep-z.png" }));

import { PetCanvas } from "./PetCanvas";
import { MATRIX_COLUMN_COUNT } from "../features/interaction/matrix-rain";
import type { PetState } from "../features/worker-status/types";

const resting: PetState = { kind: "resting" };
const working: PetState = {
  kind: "working",
  hasProcessPid: true,
  pid: 42,
  taskName: "推理任务",
};
const unifiedWorking: PetState = {
  kind: "working",
  hasProcessPid: false,
  taskName: "统一任务",
};
const finishing: PetState = { kind: "finishing", endedAtMs: 1000 };

function matrixCount(markup: string): number {
  return (markup.match(/class="matrix-column/g) ?? []).length;
}

function sleepZCount(markup: string): number {
  return (markup.match(/class="sleep-z /g) ?? []).length;
}

describe("PetCanvas visualKind 优先级", () => {
  it("真实休息 + visualKind=working -> 工作图、矩阵雨，无 ZZZ", () => {
    const markup = renderToStaticMarkup(
      <PetCanvas state={resting} visualKind="working" />,
    );
    expect(markup).toContain('data-state="working"');
    expect(markup).toContain('src="/pet-working.png"');
    expect(matrixCount(markup)).toBe(MATRIX_COLUMN_COUNT);
    expect(sleepZCount(markup)).toBe(0);
  });

  it("真实工作 + visualKind=resting -> 休息图、ZZZ，无矩阵雨", () => {
    const markup = renderToStaticMarkup(
      <PetCanvas state={working} visualKind="resting" />,
    );
    expect(markup).toContain('data-state="resting"');
    expect(markup).toContain('src="/pet-resting.png"');
    expect(matrixCount(markup)).toBe(0);
    expect(sleepZCount(markup)).toBe(3);
  });

  it("真实工作 + visualKind=disconnected -> 黑白断线图，不沿用真实 state.kind", () => {
    const markup = renderToStaticMarkup(
      <PetCanvas state={working} visualKind="disconnected" />,
    );
    expect(markup).toContain('data-state="disconnected"');
    expect(markup).toContain('src="/pet-disconnected.png"');
    expect(markup).not.toContain("signal-wave");
    expect(matrixCount(markup)).toBe(0);
    expect(sleepZCount(markup)).toBe(0);
  });
});

describe("PetCanvas 无 visualKind 时跟随真实状态", () => {
  it("休息态渲染 ZZZ", () => {
    const markup = renderToStaticMarkup(<PetCanvas state={resting} />);
    expect(markup).toContain('data-state="resting"');
    expect(markup).toContain('src="/pet-resting.png"');
    expect(sleepZCount(markup)).toBe(3);
  });

  it("工作态渲染矩阵雨", () => {
    const markup = renderToStaticMarkup(<PetCanvas state={working} />);
    expect(markup).toContain('data-state="working"');
    expect(markup).toContain('src="/pet-working.png"');
    expect(matrixCount(markup)).toBe(MATRIX_COLUMN_COUNT);
  });

  it("统一任务无 PID 工作态同样渲染工作图", () => {
    const markup = renderToStaticMarkup(<PetCanvas state={unifiedWorking} />);
    expect(markup).toContain('data-state="working"');
    expect(markup).toContain('src="/pet-working.png"');
    expect(matrixCount(markup)).toBe(MATRIX_COLUMN_COUNT);
    expect(sleepZCount(markup)).toBe(0);
  });

  it("收尾期沿用工作视觉", () => {
    const markup = renderToStaticMarkup(<PetCanvas state={finishing} />);
    expect(markup).toContain('data-state="finishing"');
    expect(markup).toContain('src="/pet-working.png"');
    expect(matrixCount(markup)).toBe(MATRIX_COLUMN_COUNT);
  });
});

describe("PetCanvas 右键入口", () => {
  it("角色 img 挂载 onContextMenu 入口", () => {
    const markup = renderToStaticMarkup(
      <PetCanvas state={resting} onCharacterContextMenu={() => undefined} />,
    );
    expect(markup).toContain("pet-character");
    expect(markup).toContain('draggable="false"');
  });
});

describe("PetCanvas 灰阶断线状态", () => {
  const disconnected: PetState = { kind: "disconnected", reason: "timeout" };

  it("断线只渲染灰阶角色原图，无矩阵雨、ZZZ 或头顶装饰", () => {
    const markup = renderToStaticMarkup(<PetCanvas state={disconnected} />);
    expect(markup).toContain('data-state="disconnected"');
    expect(markup).toContain('src="/pet-disconnected.png"');
    expect(markup).not.toContain("signal-wave");
    expect(matrixCount(markup)).toBe(0);
    expect(sleepZCount(markup)).toBe(0);
  });

  it("所有状态都不渲染额外的断线头顶装饰", () => {
    for (const state of [working, finishing, resting, disconnected]) {
      const markup = renderToStaticMarkup(<PetCanvas state={state} />);
      expect(markup).not.toContain("signal-wave");
    }
  });
});
