import { describe, expect, it } from "vitest";
import { fallbackPreviewMenuPosition } from "./use-preview-menu";

describe("fallbackPreviewMenuPosition", () => {
  it("keeps the preview menu inside the 240px pet canvas", () => {
    expect(fallbackPreviewMenuPosition(-10, -20)).toEqual({ x: 4, y: 4 });
    expect(fallbackPreviewMenuPosition(60, 40)).toEqual({ x: 60, y: 40 });
    expect(fallbackPreviewMenuPosition(230, 220)).toEqual({ x: 108, y: 82 });
  });
});
