import { describe, expect, it } from "vitest";
import { shouldDismissPreviewMenu } from "./preview-menu-dismiss";

describe("preview menu dismissal", () => {
  it("左键点击菜单外区域时收起菜单", () => {
    expect(shouldDismissPreviewMenu(0, false)).toBe(true);
  });

  it("点击菜单项本身或非左键不收起", () => {
    expect(shouldDismissPreviewMenu(0, true)).toBe(false);
    expect(shouldDismissPreviewMenu(2, false)).toBe(false);
  });
});
