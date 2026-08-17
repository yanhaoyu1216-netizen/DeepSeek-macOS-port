import { describe, expect, it } from "vitest";
import {
  VISUAL_PREVIEW_DURATION_MS,
  visualPreviewLabel,
} from "./use-visual-preview";

describe("visual preview metadata", () => {
  it("uses a fixed ten-second preview window", () => {
    expect(VISUAL_PREVIEW_DURATION_MS).toBe(10_000);
  });

  it("labels every visual-only state", () => {
    expect(visualPreviewLabel("working")).toBe("工作中");
    expect(visualPreviewLabel("resting")).toBe("休息");
    expect(visualPreviewLabel("disconnected")).toBe("断线");
  });
});
