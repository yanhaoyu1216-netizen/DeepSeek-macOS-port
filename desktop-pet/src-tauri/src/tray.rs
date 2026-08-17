//! 系统托盘：显示/隐藏、打开 Monitor、锁定/解锁、恢复默认位置、退出。

use deepseek_pet_core::UiSettings;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::TrayIconBuilder;
use tauri::AppHandle;

pub const TRAY_ID: &str = "pet-tray";

fn build_menu(app: &AppHandle, settings: &UiSettings) -> tauri::Result<Menu<tauri::Wry>> {
    let show_label = if settings.visible {
        "隐藏小助手"
    } else {
        "显示小助手"
    };
    let lock_label = if settings.locked {
        "解锁位置"
    } else {
        "锁定位置"
    };
    let show_hide = MenuItem::with_id(app, "toggle_visible", show_label, true, None::<&str>)?;
    let open_monitor = MenuItem::with_id(
        app,
        "open_monitor",
        "打开 Worker Monitor",
        true,
        None::<&str>,
    )?;
    let toggle_lock = MenuItem::with_id(app, "toggle_lock", lock_label, true, None::<&str>)?;
    let restore_position =
        MenuItem::with_id(app, "restore_position", "恢复默认位置", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let separator = PredefinedMenuItem::separator(app)?;
    Menu::with_items(
        app,
        &[
            &show_hide,
            &open_monitor,
            &toggle_lock,
            &restore_position,
            &separator,
            &quit,
        ],
    )
}

/// 用当前可见/锁定状态重建菜单（状态变化后刷新标签）。
pub fn refresh_tray(app: &AppHandle, settings: &UiSettings) {
    let Some(tray) = app.tray_by_id(TRAY_ID) else {
        return;
    };
    if let Ok(menu) = build_menu(app, settings) {
        let _ = tray.set_menu(Some(menu));
    }
}

/// 托盘图标：构建时嵌入已提取主体的 32x32 RGBA 数据。
fn tray_icon_image() -> tauri::image::Image<'static> {
    const SIZE: u32 = 32;
    tauri::image::Image::new(include_bytes!("../icons/tray-icon.rgba"), SIZE, SIZE)
}

pub fn build_tray(app: &AppHandle, settings: &UiSettings) -> tauri::Result<()> {
    let menu = build_menu(app, settings)?;
    TrayIconBuilder::with_id(TRAY_ID)
        .icon(tray_icon_image())
        .menu(&menu)
        .show_menu_on_left_click(false)
        .tooltip("DeepSeek 桌面小助手")
        .on_menu_event(|app, event| match event.id.as_ref() {
            "toggle_visible" => crate::toggle_visible(app),
            "open_monitor" => crate::open_monitor(app),
            "toggle_lock" => crate::toggle_lock(app),
            "restore_position" => crate::restore_default_position(app),
            "quit" => crate::quit(app),
            _ => {}
        })
        .build(app)?;
    Ok(())
}
