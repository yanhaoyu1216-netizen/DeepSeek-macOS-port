import { useCallback, useEffect, useState } from "react";

/** 预览只影响角色视觉表现，十秒后无条件回到轮询到的真实状态。 */
export const VISUAL_PREVIEW_DURATION_MS = 10_000;

export type VisualPreviewKind = "working" | "resting" | "disconnected";

export function visualPreviewLabel(kind: VisualPreviewKind): string {
  switch (kind) {
    case "working":
      return "工作中";
    case "resting":
      return "休息";
    case "disconnected":
      return "断线";
  }
}

export function useVisualPreview() {
  const [previewKind, setPreviewKind] = useState<VisualPreviewKind>();
  const [previewAt, setPreviewAt] = useState<number | null>(null);

  useEffect(() => {
    if (!previewKind || previewAt === null) {
      return;
    }
    const timer = window.setTimeout(
      () => {
        setPreviewKind(undefined);
        setPreviewAt(null);
      },
      VISUAL_PREVIEW_DURATION_MS,
    );
    return () => window.clearTimeout(timer);
  }, [previewKind, previewAt]);

  const showPreview = useCallback((kind: VisualPreviewKind) => {
    setPreviewKind(kind);
    // 每次点击都重新计时，即使连续选择同一状态也保证完整的 10 秒。
    setPreviewAt(Date.now());
  }, []);

  const clearPreview = useCallback(() => {
    setPreviewKind(undefined);
    setPreviewAt(null);
  }, []);

  return { previewKind, showPreview, clearPreview };
}
