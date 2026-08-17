import { useCallback, useEffect, useRef, useState } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { invoke } from "@tauri-apps/api/core";
import {
  initialGestureState,
  reduceGesture,
} from "./pointer-gesture";

/** 固定 Monitor URL；不接受任何用户输入拼接。 */
export const MONITOR_URL = "http://127.0.0.1:4174/";

export interface PetGestureHandlers {
  onPointerDown: (event: ReactPointerEvent<HTMLElement>) => void;
  onPointerMove: (event: ReactPointerEvent<HTMLElement>) => void;
  onPointerUp: (event: ReactPointerEvent<HTMLElement>) => void;
  onPointerCancel: (event: ReactPointerEvent<HTMLElement>) => void;
}

export interface PetGestureState {
  handlers: PetGestureHandlers;
  /** 打开 Monitor 失败时的短暂非阻塞提示状态。 */
  monitorOpenError: boolean;
}

function pointerPosition(event: ReactPointerEvent<HTMLElement>) {
  return { x: event.clientX, y: event.clientY, time: performance.now() };
}

/**
 * 双击检查并按需打开 Monitor、长按/移动进入窗口原生拖动；锁定时禁用全部手势。
 * 浏览器环境（非 Tauri）中拖动与打开会失败，仅保留开发回退提示。
 */
export function usePetGestures(enabled: boolean): PetGestureState {
  const gestureRef = useRef(initialGestureState());
  const [monitorOpenError, setMonitorOpenError] = useState(false);

  useEffect(() => {
    if (!enabled) {
      gestureRef.current = initialGestureState();
    }
  }, [enabled]);

  const handleOpenMonitor = useCallback(async () => {
    try {
      await invoke("open_monitor_if_absent");
      setMonitorOpenError(false);
    } catch {
      setMonitorOpenError(true);
      window.setTimeout(() => setMonitorOpenError(false), 2500);
    }
  }, []);

  const onPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      if (!enabled || event.button !== 0) {
        return;
      }
      event.preventDefault();
      const transition = reduceGesture(gestureRef.current, {
        kind: "down",
        ...pointerPosition(event),
      });
      gestureRef.current = transition.state;
      event.currentTarget.setPointerCapture?.(event.pointerId);
    },
    [enabled],
  );

  const onPointerMove = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      if (!enabled) {
        return;
      }
      const transition = reduceGesture(gestureRef.current, {
        kind: "move",
        ...pointerPosition(event),
      });
      gestureRef.current = transition.state;
      if (transition.decision.kind === "start-drag") {
        // 原生拖动接管窗口；之后的 pointerup 不再触发短按。
        getCurrentWindow()
          .startDragging()
          .catch(() => {
            // 浏览器环境没有原生拖动；回退为不拖动。
          });
      }
    },
    [enabled],
  );

  const onPointerUp = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      if (!enabled) {
        return;
      }
      const transition = reduceGesture(gestureRef.current, {
        kind: "up",
        ...pointerPosition(event),
      });
      gestureRef.current = transition.state;
      if (transition.decision.kind === "open-monitor") {
        void handleOpenMonitor();
      }
    },
    [enabled, handleOpenMonitor],
  );

  const onPointerCancel = useCallback((event: ReactPointerEvent<HTMLElement>) => {
    event.preventDefault();
    const transition = reduceGesture(gestureRef.current, { kind: "cancel" });
    gestureRef.current = transition.state;
  }, []);

  return {
    handlers: {
      onPointerDown,
      onPointerMove,
      onPointerUp,
      onPointerCancel,
    },
    monitorOpenError,
  };
}
