import { describe, expect, it } from "vitest";
import {
  DEFAULT_MARGIN,
  DEFAULT_SETTINGS,
  clampPosition,
  defaultPosition,
  sanitizeSettings,
} from "./types";

describe("sanitizeSettings", () => {
  it("合法设置原样保留", () => {
    const raw = {
      version: 1,
      locked: true,
      visible: false,
      position: { x: 1200, y: 620, monitor: "\\\\.\\DISPLAY1", scaleFactor: 1.25 },
    };
    expect(sanitizeSettings(raw)).toEqual(raw);
  });

  it("非法输入回退默认值", () => {
    expect(sanitizeSettings(null)).toEqual(DEFAULT_SETTINGS);
    expect(sanitizeSettings("oops")).toEqual(DEFAULT_SETTINGS);
    expect(sanitizeSettings([1])).toEqual(DEFAULT_SETTINGS);
    expect(sanitizeSettings({ version: 2 })).toEqual(DEFAULT_SETTINGS);
    expect(sanitizeSettings({ version: 1, locked: "yes" })).toEqual({
      ...DEFAULT_SETTINGS,
      locked: false,
    });
    expect(
      sanitizeSettings({ version: 1, position: { x: "1", y: 2 } }),
    ).toEqual(DEFAULT_SETTINGS);
  });

  it("缺失字段使用默认值", () => {
    expect(sanitizeSettings({ version: 1 })).toEqual(DEFAULT_SETTINGS);
    const raw = { version: 1, locked: true, position: { x: 1, y: 2 } };
    const parsed = sanitizeSettings(raw);
    expect(parsed.locked).toBe(true);
    expect(parsed.visible).toBe(true);
    expect(parsed.position?.scaleFactor).toBe(1);
  });
});

describe("defaultPosition", () => {
  it("主屏右下方留 24px 边距", () => {
    expect(defaultPosition({ x: 0, y: 0, width: 1920, height: 1080 })).toEqual({
      x: 1920 - 240 - DEFAULT_MARGIN,
      y: 1080 - 240 - DEFAULT_MARGIN,
    });
  });

  it("区域小于窗口时贴原点", () => {
    expect(defaultPosition({ x: 0, y: 0, width: 100, height: 100 })).toEqual({
      x: 0,
      y: 0,
    });
  });
});

describe("clampPosition", () => {
  const area = { x: 0, y: 0, width: 1920, height: 1080 };

  it("可见位置不动", () => {
    expect(clampPosition(100, 100, area)).toEqual({
      x: 100,
      y: 100,
      adjusted: false,
    });
  });

  it("越界位置夹回可见区域并标记调整", () => {
    expect(clampPosition(-500, 5000, area)).toEqual({
      x: 0,
      y: 1080 - 240 - DEFAULT_MARGIN,
      adjusted: true,
    });
  });
});
