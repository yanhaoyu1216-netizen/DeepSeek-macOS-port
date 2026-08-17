import { useCallback, useEffect, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import {
  DEFAULT_SETTINGS,
  sanitizeSettings,
  type AppSettings,
} from "./types";

export interface AppSettingsApi {
  /** 设置是否已从 Rust 壳层读取完成（失败时按默认值继续）。 */
  ready: boolean;
  locked: boolean;
  visible: boolean;
  setLocked: (locked: boolean) => Promise<void>;
  setVisible: (visible: boolean) => Promise<void>;
}

/**
 * 读取并更新持久化设置。Rust 壳层负责原子写盘与位置恢复；
 * 前端只保留锁定/可见状态的内存视图。
 */
export function useAppSettings(): AppSettingsApi {
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_SETTINGS);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let unlisten: UnlistenFn | undefined;

    listen<unknown>("settings-changed", (event) => {
      if (!cancelled) {
        setSettings(sanitizeSettings(event.payload));
        setReady(true);
      }
    })
      .then((unlistenFn) => {
        if (cancelled) {
          unlistenFn();
          return;
        }
        unlisten = unlistenFn;
        void invoke<unknown>("get_settings")
          .then((raw) => {
            if (!cancelled) {
              setSettings(sanitizeSettings(raw));
              setReady(true);
            }
          })
          .catch(() => {
            if (!cancelled) {
              setSettings({ ...DEFAULT_SETTINGS });
              setReady(true);
            }
          });
      })
      .catch(() => {
        if (!cancelled) {
          setSettings({ ...DEFAULT_SETTINGS });
          setReady(true);
        }
      });

    return () => {
      cancelled = true;
      unlisten?.();
    };
  }, []);

  const setLocked = useCallback(async (locked: boolean) => {
    setSettings((previous) => ({ ...previous, locked }));
    try {
      await invoke("set_locked", { locked });
    } catch {
      // 持久化失败不影响本次会话内生效；下次启动回到磁盘值。
    }
  }, []);

  const setVisible = useCallback(async (visible: boolean) => {
    setSettings((previous) => ({ ...previous, visible }));
    try {
      await invoke("set_visible", { visible });
    } catch {
      // 同上：托盘/窗口仍可继续使用。
    }
  }, []);

  return {
    ready,
    locked: settings.locked,
    visible: settings.visible,
    setLocked,
    setVisible,
  };
}
