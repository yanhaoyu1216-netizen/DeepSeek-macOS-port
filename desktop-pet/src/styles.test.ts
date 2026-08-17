import { describe, expect, it } from "vitest";
import styles from "./styles.css?raw";

function ruleBlock(selector: string): string {
  const start = styles.indexOf(selector);
  expect(start, `selector ${selector} not found`).toBeGreaterThanOrEqual(0);
  const open = styles.indexOf("{", start);
  const close = styles.indexOf("}", open);
  return styles.slice(open + 1, close);
}

function keyframesBlock(name: string): string {
  const match = styles.match(
    new RegExp(`@keyframes ${name}\\s*\\{([\\s\\S]*?)\\n\\}`),
  );
  expect(match, `@keyframes ${name} not found`).not.toBeNull();
  return match?.[1] ?? "";
}

describe("断线视觉 CSS 约束", () => {
  it("断线角色使用灰阶与更明显但平滑的轻晃", () => {
    const rule = ruleBlock(
      '.pet-canvas[data-state="disconnected"] .pet-character',
    );
    expect(rule).toMatch(/grayscale\(1\)/);
    expect(rule).toMatch(/pet-shake 2\.2s/);

    const keyframes = keyframesBlock("pet-shake");
    const frames = [
      ...keyframes.matchAll(/(?:^|,)\s*(\d+(?:\.\d+)?)%\s*\{([^}]*)\}/gm),
    ];
    expect(frames.length).toBeGreaterThanOrEqual(4);

    for (const [, , body] of frames) {
      for (const [, x, y] of body.matchAll(
        /translate\(\s*(-?\d+(?:\.\d+)?)px,\s*(-?\d+(?:\.\d+)?)px\s*\)/g,
      )) {
        expect(Math.abs(parseFloat(x))).toBeLessThanOrEqual(3);
        expect(Math.abs(parseFloat(y))).toBeLessThanOrEqual(1);
      }
    }
  });

  it("断线状态不定义任何头顶装饰", () => {
    expect(styles).not.toContain("signal-wave");
    expect(styles).not.toContain("link-break-mark");
    expect(styles).not.toContain("signal-police-flash");
  });

  it("已取消扫描噪点和额外断线氛围层", () => {
    expect(styles).not.toContain("disconnect-atmosphere");
    expect(styles).not.toContain("disconnect-scan-noise");
  });
});

describe("prefers-reduced-motion CSS 选择器", () => {
  it("reduced-motion 下关闭角色轻晃", () => {
    const reducedStart = styles.indexOf(
      "@media (prefers-reduced-motion: reduce)",
    );
    expect(reducedStart).toBeGreaterThanOrEqual(0);
    const reduced = styles.slice(reducedStart);

    for (const selector of [".pet-character"]) {
      expect(reduced).toContain(selector);
    }
    expect(reduced).toMatch(/animation:\s*none\s*!important/);
  });
});

describe("底部状态栏不被角色图遮挡", () => {
  it("pet-root 建立单一层叠上下文，保证子级 z-index 稳定生效", () => {
    const rule = ruleBlock(".pet-root");
    expect(rule).toMatch(/isolation:\s*isolate/);
  });

  it("角色画布为底部状态胶囊预留安全区且不撑破窗口", () => {
    const rule = ruleBlock(".pet-canvas");
    expect(rule).toMatch(/box-sizing:\s*border-box/);
    const paddingBottom = Number(
      rule.match(/padding-bottom:\s*(\d+)px/)?.[1] ?? 0,
    );
    expect(paddingBottom).toBeGreaterThanOrEqual(28);
  });

  it("状态胶囊层级高于角色图，且是纯展示层", () => {
    const character = ruleBlock(".pet-character");
    const bar = ruleBlock(".task-timer-bar");
    const characterZ = Number(
      character.match(/z-index:\s*(\d+)/)?.[1] ?? 0,
    );
    const barZ = Number(bar.match(/z-index:\s*(\d+)/)?.[1] ?? 0);
    expect(barZ).toBeGreaterThan(characterZ);
    expect(bar).toMatch(/pointer-events:\s*none/);
  });

  it("长文本在状态胶囊内省略而非横向撑破或溢出", () => {
    const bar = ruleBlock(".task-timer-bar");
    expect(bar).toMatch(/box-sizing:\s*border-box/);
    expect(bar).toMatch(/min-width:\s*0/);
    expect(bar).toMatch(/overflow:\s*hidden/);
    expect(bar).toMatch(/max-width:\s*calc\(100%\s*-\s*8px\)/);

    const slot = ruleBlock(".task-timer-slot");
    expect(slot).toMatch(/white-space:\s*nowrap/);
    expect(slot).toMatch(/overflow:\s*hidden/);
    expect(slot).toMatch(/text-overflow:\s*ellipsis/);
    expect(slot).toMatch(/min-width:\s*0/);
  });
});
