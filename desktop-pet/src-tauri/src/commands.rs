//! 前端可调用的 Tauri 命令。

use deepseek_pet_core::{StatusPoller, UiSettings};
use tauri::{AppHandle, State};

use crate::{
    browser_window, monitor_presence, settings_to_json, status_relay, update_settings, window,
    AppState, MONITOR_URL,
};

/// 初始读取命令：前端挂载时调用，保证首屏不依赖事件时序。
#[tauri::command]
pub(crate) fn latest_status(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let guard = state.poller.lock().map_err(|error| error.to_string())?;
    let snapshot = guard.as_ref().and_then(StatusPoller::latest);
    Ok(match snapshot {
        Some(snapshot) => status_relay::snapshot_to_event(&snapshot),
        None => serde_json::json!({
            "kind": "disconnected",
            "reason": "unavailable",
        }),
    })
}

/// 并行任务计时数据：只读 Monitor 的 `/api/tasks`，在 Rust 侧裁剪为计时所需字段。
/// 绝不含 run_id、任务名、thread 标题、模型、费用或密钥；失败时前端隐藏计时条。
#[tauri::command]
pub(crate) async fn task_slots() -> Result<serde_json::Value, String> {
    let slots = tauri::async_runtime::spawn_blocking(deepseek_pet_core::fetch_task_slots)
        .await
        .map_err(|error| error.to_string())?
        .map_err(|error| error.to_string())?;
    let payload: Vec<serde_json::Value> = slots
        .into_iter()
        .map(|slot| {
            serde_json::json!({
                "status": slot.status,
                "startedAt": slot.started_at,
                "elapsedSeconds": slot.elapsed_seconds,
                "slotReleased": slot.slot_released,
                "slotNote": slot.slot_note,
            })
        })
        .collect();
    Ok(serde_json::Value::Array(payload))
}

#[tauri::command]
pub(crate) fn open_preview_menu(app: AppHandle, x: f64, y: f64) -> Result<(), String> {
    window::open_preview_menu_window(&app, x, y).map_err(|error| error.to_string())
}

#[tauri::command]
pub(crate) fn get_settings(state: State<'_, AppState>) -> Result<serde_json::Value, String> {
    let guard = state.settings.lock().map_err(|error| error.to_string())?;
    Ok(settings_to_json(&guard))
}

#[tauri::command]
pub(crate) fn set_locked(app: AppHandle, locked: bool) -> Result<(), String> {
    update_settings(&app, |settings| UiSettings {
        locked,
        ..settings.clone()
    });
    Ok(())
}

#[tauri::command]
pub(crate) fn set_visible(app: AppHandle, visible: bool) -> Result<(), String> {
    update_settings(&app, |settings| UiSettings {
        visible,
        ..settings.clone()
    });
    Ok(())
}

/// 角色双击时才读取一次 Monitor 页面存在性；页面已开则不创建新浏览器标签。
#[tauri::command]
pub(crate) fn open_monitor_if_absent() -> Result<(), String> {
    let presence = monitor_presence::is_open();
    let presence_open = matches!(&presence, Ok(true));
    // 仅当 Monitor 页面在线时尝试复用既有浏览器窗口；失败则回退为新开页面。
    let restored = presence_open && browser_window::restore_monitor_window();
    if browser_window::should_open_new_page(presence_open, restored) {
        tauri_plugin_opener::open_url(MONITOR_URL, None::<&str>).map_err(|error| error.to_string())
    } else {
        Ok(())
    }
}
