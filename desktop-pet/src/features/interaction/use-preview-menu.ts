import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent,
  type PointerEvent,
} from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import {
  loadCharacterAlpha,
  shouldOpenVisualMenu,
  type Size,
} from "./pet-hit-test";
import { shouldDismissPreviewMenu } from "./preview-menu-dismiss";
import type { VisualPreviewKind } from "./use-visual-preview";

declare global {
  interface Window {
    __TAURI_INTERNALS__?: unknown;
  }
}

interface PreviewMenuPosition {
  x: number;
  y: number;
}

interface UsePreviewMenuOptions {
  locked: boolean;
  onSelect: (kind: VisualPreviewKind) => void;
}

/** 浏览器预览使用的 DOM 菜单坐标；真实 Tauri 环境使用独立系统窗口。 */
export function fallbackPreviewMenuPosition(
  clientX: number,
  clientY: number,
): PreviewMenuPosition {
  return {
    x: Math.min(Math.max(clientX, 4), 108),
    y: Math.min(Math.max(clientY, 4), 82),
  };
}

/**
 * 视觉预览菜单交互：角色透明区域命中、系统菜单 IPC、浏览器 fallback，
 * 以及菜单选择/失焦清理。PetApp 只负责渲染返回的状态。
 */
export function usePreviewMenu({ locked, onSelect }: UsePreviewMenuOptions) {
  const [previewMenu, setPreviewMenu] = useState<PreviewMenuPosition>();
  const previewMenuRef = useRef<HTMLDivElement>(null);

  // 透明桌宠窗口以外的点击不会传入 React；系统窗口失焦时收起 fallback 菜单。
  useEffect(() => {
    const dismiss = () => setPreviewMenu(undefined);
    window.addEventListener("blur", dismiss);
    return () => window.removeEventListener("blur", dismiss);
  }, []);

  // 系统级菜单窗口选中后通过 Tauri 事件回传（仅 Tauri 环境）。
  useEffect(() => {
    if (!window.__TAURI_INTERNALS__) {
      return;
    }
    let disposed = false;
    let unlisten: (() => void) | undefined;
    void listen<VisualPreviewKind>("preview-selected", (event) => {
      if (!disposed) {
        onSelect(event.payload);
      }
    })
      .then((unlistenFn) => {
        if (disposed) {
          unlistenFn();
        } else {
          unlisten = unlistenFn;
        }
      });
    return () => {
      disposed = true;
      unlisten?.();
    };
  }, [onSelect]);

  const openVisualMenuOnBody = useCallback(
    (event: MouseEvent<HTMLImageElement>) => {
      event.preventDefault();
      if (locked) {
        return;
      }
      const target = event.currentTarget;
      const rect = target.getBoundingClientRect();
      const element: Size = { width: rect.width, height: rect.height };
      const offsetX = event.clientX - rect.left;
      const offsetY = event.clientY - rect.top;
      const clientX = event.clientX;
      const clientY = event.clientY;
      const imageUrl = target.currentSrc || target.src;

      void loadCharacterAlpha(imageUrl).then((mask) => {
        if (
          !shouldOpenVisualMenu({
            locked,
            mask,
            element,
            offsetX,
            offsetY,
          })
        ) {
          return;
        }
        if (window.__TAURI_INTERNALS__) {
          // 独立系统窗口：失焦自动隐藏，不受 240×240 宠物窗口边界裁切。
          void invoke("open_preview_menu", { x: clientX, y: clientY });
          return;
        }
        setPreviewMenu(fallbackPreviewMenuPosition(clientX, clientY));
      });
    },
    [locked],
  );

  const selectPreview = useCallback(
    (kind: VisualPreviewKind) => {
      onSelect(kind);
      setPreviewMenu(undefined);
    },
    [onSelect],
  );

  const dismissPreviewMenuOnOutsidePointerDown = useCallback(
    (event: PointerEvent<HTMLElement>) => {
      if (!previewMenu) {
        return;
      }
      const target = event.target;
      const targetIsInsideMenu =
        target instanceof Node && previewMenuRef.current?.contains(target) === true;
      if (shouldDismissPreviewMenu(event.button, targetIsInsideMenu)) {
        setPreviewMenu(undefined);
      }
    },
    [previewMenu],
  );

  const menuStyle = previewMenu
    ? ({ left: previewMenu.x, top: previewMenu.y } satisfies CSSProperties)
    : undefined;

  return {
    previewMenu,
    previewMenuRef,
    menuStyle,
    openVisualMenuOnBody,
    selectPreview,
    dismissPreviewMenuOnOutsidePointerDown,
  };
}
