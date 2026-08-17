import { describe, expect, it } from "vitest";
import {
  HIT_ALPHA_THRESHOLD,
  type OpenMenuDecision,
  alphaAt,
  imageOffsetToSource,
  isCharacterBodyPixel,
  loadCharacterAlpha,
  shouldOpenVisualMenu,
  type AlphaMask,
} from "./pet-hit-test";

function alphaMask(width: number, height: number, alphas: number[]): AlphaMask {
  const mask = new Uint8ClampedArray(width * height * 4);
  alphas.forEach((alpha, index) => {
    mask[index * 4 + 3] = alpha;
  });
  return { mask, width, height };
}

describe("imageOffsetToSource", () => {
  it("把元素坐标按比例映射到源图像素坐标", () => {
    expect(
      imageOffsetToSource(
        60,
        30,
        { width: 240, height: 240 },
        { width: 120, height: 120 },
      ),
    ).toEqual({ x: 30, y: 15 });
  });

  it("元素边缘落在最后一个源像素内", () => {
    expect(
      imageOffsetToSource(
        239.9,
        0,
        { width: 240, height: 240 },
        { width: 120, height: 120 },
      ),
    ).toEqual({ x: 119, y: 0 });
  });

  it("越界与非法输入返回 null", () => {
    expect(
      imageOffsetToSource(
        240,
        0,
        { width: 240, height: 240 },
        { width: 120, height: 120 },
      ),
    ).toBeNull();
    expect(
      imageOffsetToSource(
        Number.NaN,
        0,
        { width: 240, height: 240 },
        { width: 120, height: 120 },
      ),
    ).toBeNull();
    expect(
      imageOffsetToSource(
        10,
        10,
        { width: 0, height: 240 },
        { width: 120, height: 120 },
      ),
    ).toBeNull();
  });
});

describe("alphaAt / isCharacterBodyPixel", () => {
  it("越界像素按透明处理", () => {
    const mask = alphaMask(2, 2, [0, 0, 0, 0, 0, 255, 0, 0]);
    expect(alphaAt(mask.mask, mask.width, 99, 99)).toBe(0);
  });

  it("只有 alpha 超过阈值的像素算角色主体", () => {
    const mask = alphaMask(2, 2, [
      0,
      HIT_ALPHA_THRESHOLD,
      0,
      255,
    ]);
    const element = { width: 2, height: 2 };
    expect(isCharacterBodyPixel(mask, element, 1.5, 1.5)).toBe(true);
    expect(isCharacterBodyPixel(mask, element, 0.5, 0.5)).toBe(false);
    // 恰好等于阈值的抗锯齿边缘像素不算主体。
    expect(isCharacterBodyPixel(mask, element, 1.5, 0.5)).toBe(false);
  });
});

describe("shouldOpenVisualMenu", () => {
  const bodyMask = alphaMask(2, 2, [0, 0, 0, 255]);
  const base: OpenMenuDecision = {
    locked: false,
    mask: bodyMask,
    element: { width: 2, height: 2 },
    offsetX: 1.5,
    offsetY: 1.5,
  };

  it("锁定态即使点在主体上也不开菜单", () => {
    expect(
      shouldOpenVisualMenu({ ...base, locked: true }),
    ).toBe(false);
  });

  it("掩码缺失（解码失败）时 fail-closed", () => {
    expect(
      shouldOpenVisualMenu({ ...base, mask: null }),
    ).toBe(false);
  });

  it("透明空白处不开菜单", () => {
    expect(
      shouldOpenVisualMenu({
        ...base,
        locked: false,
        offsetX: 0.5,
        offsetY: 0.5,
      }),
    ).toBe(false);
  });

  it("未锁定且命中主体像素时打开菜单", () => {
    expect(
      shouldOpenVisualMenu({ ...base, locked: false }),
    ).toBe(true);
  });
});

describe("loadCharacterAlpha", () => {
  it("非 DOM 环境返回 null，调用方按不开菜单处理", async () => {
    await expect(loadCharacterAlpha("pet-working.png")).resolves.toBeNull();
  });
});
