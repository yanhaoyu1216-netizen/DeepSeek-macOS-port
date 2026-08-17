//! Tauri 2 薄壳（第二阶段）。
//!
//! - 启动核心轮询器，可靠推送最新状态事件，并提供初始读取命令；
//! - 透明底层角色窗口（240×240、无边框、无阴影、跳过任务栏）；
//! - 托盘：显示/隐藏、打开 Monitor、锁定/解锁、恢复默认位置、退出；
//! - 关闭窗口隐藏到托盘，只有托盘“退出”真正终止；
//! - 位置/锁定/可见持久化，拖动结束防抖保存，恢复时处理 DPI 与显示器丢失。

mod browser_window;
mod commands;
mod monitor_presence;
mod settings;
mod single_instance;
mod status_relay;
mod tray;
mod update_handoff;
mod window;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use deepseek_pet_core::{StatusPoller, UiSettings};
use tauri::{AppHandle, Emitter, LogicalPosition, Manager, Position};

/// 固定 Monitor URL；不接受任何用户输入拼接，也绝不指向其它路径。
pub const MONITOR_URL: &str = "http://127.0.0.1:4174/";
/// 事件名：Rust 轮询器 -> 前端。
pub const STATUS_EVENT: &str = "worker-status";
/// 设置同步事件：托盘与角色窗口共享同一锁定/可见状态。
pub const SETTINGS_EVENT: &str = "settings-changed";

pub struct AppState {
    pub settings: Mutex<UiSettings>,
    pub store: settings::SettingsStore,
    pub poller: Mutex<Option<StatusPoller>>,
    pub quitting: AtomicBool,
    pub position_saver: Mutex<Option<window::PositionSaver>>,
}

fn settings_to_json(settings: &UiSettings) -> serde_json::Value {
    serde_json::json!({
        "version": settings.version,
        "locked": settings.locked,
        "visible": settings.visible,
        "position": settings.position.as_ref().map(|position| serde_json::json!({
            "x": position.x,
            "y": position.y,
            "monitor": &position.monitor,
            "scaleFactor": position.scale_factor,
        })),
    })
}

/// 更新内存设置、原子落盘并刷新托盘菜单标签。
fn update_settings<F>(app: &AppHandle, update: F)
where
    F: FnOnce(&UiSettings) -> UiSettings,
{
    let state = app.state::<AppState>();
    let next = {
        let Ok(mut guard) = state.settings.lock() else {
            return;
        };
        let next = update(&guard);
        *guard = next.clone();
        next
    };
    let _ = state.store.save(&next);
    tray::refresh_tray(app, &next);
    let _ = app.emit(SETTINGS_EVENT, settings_to_json(&next));
}

/// 读取当前窗口位置（逻辑像素 + 所在显示器），更新并保存设置。
fn save_current_position(app: &AppHandle) {
    let state = app.state::<AppState>();
    let Some(window) = app.get_webview_window("pet") else {
        return;
    };
    let updated = {
        let Ok(guard) = state.settings.lock() else {
            return;
        };
        window::capture_current_position(&window, &guard)
    };
    let _ = state.store.save(&updated);
    if let Ok(mut settings) = state.settings.lock() {
        *settings = updated;
    };
}

fn toggle_visible(app: &AppHandle) {
    let Some(window) = app.get_webview_window("pet") else {
        return;
    };
    let visible = window.is_visible().unwrap_or(false);
    if visible {
        let _ = window.hide();
    } else {
        window::show_pet_window(&window);
    }
    update_settings(app, |settings| UiSettings {
        visible: !visible,
        ..settings.clone()
    });
}

fn open_monitor(_app: &AppHandle) {
    let _ = tauri_plugin_opener::open_url(MONITOR_URL, None::<&str>);
}

fn toggle_lock(app: &AppHandle) {
    let locked = app
        .state::<AppState>()
        .settings
        .lock()
        .map(|guard| !guard.locked)
        .unwrap_or(false);
    update_settings(app, |settings| UiSettings {
        locked,
        ..settings.clone()
    });
}

fn restore_default_position(app: &AppHandle) {
    let Some(window) = app.get_webview_window("pet") else {
        return;
    };
    let (x, y) = window::default_position(app);
    let _ = window.set_position(Position::Logical(LogicalPosition::new(x, y)));
    save_current_position(app);
}

fn quit(app: &AppHandle) {
    save_current_position(app);
    let state = app.state::<AppState>();
    state.quitting.store(true, Ordering::Relaxed);
    if let Ok(mut guard) = state.poller.lock() {
        if let Some(poller) = guard.as_mut() {
            poller.stop();
        }
    }
    app.exit(0);
}

pub fn run() {
    let _instance_guard = match single_instance::acquire() {
        Ok(single_instance::AcquireResult::Primary(guard)) => guard,
        Ok(single_instance::AcquireResult::AlreadyRunning) => {
            // 已有实例在运行（通常是安装/更新新版时启动了新 app）：
            // 请求旧实例正常退出（保存状态），等待其释放锁后接管。
            match single_instance::request_quit_and_wait(Duration::from_secs(10)) {
                Some(guard) => guard,
                None => {
                    eprintln!("existing instance did not exit in time; aborting start");
                    return;
                }
            }
        }
        Err(error) => {
            eprintln!("failed to acquire single-instance mutex: {error}");
            return;
        }
    };

    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![
            commands::latest_status,
            commands::task_slots,
            commands::get_settings,
            commands::set_locked,
            commands::set_visible,
            commands::open_monitor_if_absent,
            commands::open_preview_menu
        ])
        .on_window_event(|window, event| match event {
            tauri::WindowEvent::CloseRequested { api, .. } => {
                let app = window.app_handle();
                if app.state::<AppState>().quitting.load(Ordering::Relaxed) {
                    return;
                }
                // 关闭窗口 = 隐藏到托盘；只有托盘“退出”真正终止。
                api.prevent_close();
                let _ = window.hide();
                update_settings(app, |settings| UiSettings {
                    visible: false,
                    ..settings.clone()
                });
            }
            tauri::WindowEvent::Moved(_) => {
                let app = window.app_handle();
                if let Ok(saver) = app.state::<AppState>().position_saver.lock() {
                    if let Some(saver) = saver.as_ref() {
                        saver.notify();
                    }
                }
            }
            tauri::WindowEvent::Focused(false) => {
                // 视觉状态菜单窗口：失去焦点即隐藏（点击窗口外/其它应用）。
                // 隐藏而非关闭，避免 Tauri 窗口异步销毁期间同名重建失败。
                if window.label() == "preview-menu" {
                    let _ = window.hide();
                }
            }
            _ => {}
        })
        .setup(|app| {
            // macOS：以菜单栏/托盘助手运行，不常驻 Dock；其它平台保持默认行为。
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);

            let app_handle = app.handle();
            let config_dir = app.path().app_config_dir()?;
            let store = settings::SettingsStore::new(&config_dir);
            let initial = store.load();
            let poller = StatusPoller::spawn();

            let saver_app = app_handle.clone();
            let position_saver = window::PositionSaver::spawn(move || {
                save_current_position(&saver_app);
            });

            app.manage(AppState {
                settings: Mutex::new(initial.clone()),
                store,
                poller: Mutex::new(Some(poller)),
                quitting: AtomicBool::new(false),
                position_saver: Mutex::new(Some(position_saver)),
            });

            let _ = window::create_pet_window(app_handle, &initial)?;
            tray::build_tray(app_handle, &initial)?;

            status_relay::spawn(app_handle.clone());
            update_handoff::spawn(app_handle);
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running DeepSeek desktop pet");
}
