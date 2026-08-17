import { useEffect, useReducer } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import {
  INITIAL_STATE,
  reducePetState,
} from "./state-machine";
import {
  FINISH_DURATION_MS,
  type PetState,
  type WorkerStatusSnapshot,
} from "./types";

/**
 * 订阅 Rust 轮询器事件并驱动状态机。
 *
 * 可靠读取策略：先注册事件监听，再调用 latest_status 拉取初始快照。
 * 两条路径都会进入同一个纯函数状态机，重复快照幂等；轮询每 2 秒
 * 持续推送，监听注册与初始读取之间即使漏掉一个事件也会被下一轮补齐，
 * 不会让前端永久停留在断线态。
 */
export function useWorkerStatus(): PetState {
  const [state, dispatch] = useReducer(reducePetState, INITIAL_STATE);

  useEffect(() => {
    let unlisten: UnlistenFn | undefined;
    let disposed = false;

    // 先订阅事件，再读取初始快照，消除两者之间的竞态窗口。
    listen<WorkerStatusSnapshot>("worker-status", (event) => {
      if (!disposed) {
        dispatch({ type: "status", snapshot: event.payload });
      }
    })
      .then((unlistenFn) => {
        if (disposed) {
          unlistenFn();
        } else {
          unlisten = unlistenFn;
          void invoke<WorkerStatusSnapshot>("latest_status")
            .then((snapshot) => {
              if (!disposed) {
                dispatch({ type: "status", snapshot });
              }
            })
            .catch(() => {
              if (!disposed) {
                dispatch({
                  type: "status",
                  snapshot: {
                    kind: "disconnected",
                    reason: "unavailable",
                  },
                });
              }
            });
        }
      })
      .catch(() => {
        if (!disposed) {
          dispatch({
            type: "status",
            snapshot: { kind: "disconnected", reason: "unavailable" },
          });
        }
      });

    return () => {
      disposed = true;
      unlisten?.();
    };
  }, []);

  useEffect(() => {
    if (state.kind !== "finishing") {
      return;
    }
    const remaining = Math.max(
      0,
      FINISH_DURATION_MS - (Date.now() - state.endedAtMs),
    );
    const timer = window.setTimeout(() => {
      dispatch({ type: "finish-timeout" });
    }, remaining);
    return () => window.clearTimeout(timer);
  }, [state]);

  return state;
}
