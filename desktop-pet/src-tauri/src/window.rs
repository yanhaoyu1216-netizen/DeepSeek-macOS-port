//! 窗口创建、位置恢复与拖动结束防抖保存。

use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use deepseek_pet_core::{
    resolve_position, LogicalRect, MonitorInfo, SavedPosition, UiSettings, DEFAULT_MARGIN,
};
use tauri::{
    AppHandle, LogicalPosition, Manager, PhysicalPosition, Position, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder,
};

/// 固定角色窗口尺寸（逻辑像素）。
pub const WINDOW_SIZE: (f64, f64) = (240.0, 240.0);

/// 视觉状态菜单窗口尺寸（逻辑像素）。
pub const PREVIEW_MENU_SIZE: (f64, f64) = (172.0, 236.0);

/// WebView2 在 Windows 上默认显示浏览器网页菜单（刷新、另存为、打印等）。
/// 必须在 React 挂载前取消默认行为，事件仍会继续冒泡到前端的状态预览菜单。
const SUPPRESS_WEBVIEW_CONTEXT_MENU_SCRIPT: &str = r#"
window.addEventListener('contextmenu', (event) => event.preventDefault(), true);
"#;

/// 菜单窗口标记脚本：前端据此渲染纯菜单视图（不依赖 URL 解析）。
pub const PREVIEW_MENU_FLAG_SCRIPT: &str = r#"
window.__PREVIEW_MENU_WINDOW__ = true;
"#;

/// 创建/复用视觉状态菜单窗口（系统级弹出，不截断、失焦即关）。
/// 创建/复用视觉状态菜单窗口（系统级弹出，不截断、失焦即隐藏）。
///
/// 窗口第一次创建后长期复用（失焦/选中后只 hide），避免 Tauri 窗口
/// 异步销毁期间同名重建失败导致菜单打不开。
pub fn open_preview_menu_window(app: &AppHandle, x: f64, y: f64) -> tauri::Result<()> {
    let pet = app
        .get_webview_window("pet")
        .ok_or_else(|| tauri::Error::WindowNotFound)?;
    let scale = pet.scale_factor().unwrap_or(1.0);
    let origin = pet.outer_position().unwrap_or(PhysicalPosition::new(0, 0));
    let (width, height) = PREVIEW_MENU_SIZE;

    // 鼠标在宠物窗口内的相对坐标 -> 屏幕物理坐标（含 DPI 换算）。
    let pointer_x = origin.x as f64 + x * scale;
    let pointer_y = origin.y as f64 + y * scale;

    // 弹出式定位：空间不足时向左/上弹（贴近系统菜单行为），再夹取到屏幕内。
    let monitor = pet
        .current_monitor()
        .ok()
        .flatten()
        .or(app.primary_monitor().ok().flatten());
    let (final_x, final_y) = if let Some(monitor) = monitor {
        let msize = monitor.size();
        let mpos = monitor.position();
        let mscale = monitor.scale_factor();
        let mw = msize.width as f64 / mscale;
        let mh = msize.height as f64 / mscale;
        let mx = mpos.x as f64 / mscale;
        let my = mpos.y as f64 / mscale;
        let logical_x = pointer_x / scale;
        let logical_y = pointer_y / scale;
        // 默认从鼠标位置向右下展开；右侧/下方放不下时向左上弹出。
        let mut target_x = logical_x;
        let mut target_y = logical_y;
        if logical_x + width > mx + mw {
            target_x = logical_x - width;
        }
        if logical_y + height > my + mh {
            target_y = logical_y - height;
        }
        (
            target_x.clamp(mx, mx + mw - width) * scale,
            target_y.clamp(my, my + mh - height) * scale,
        )
    } else {
        (pointer_x, pointer_y)
    };

    if let Some(existing) = app.get_webview_window("preview-menu") {
        // 复用：重新定位并显示，无需重建 webview。
        let _ = existing.set_position(Position::Physical(PhysicalPosition::new(
            final_x as i32,
            final_y as i32,
        )));
        let _ = existing.show();
        let _ = existing.set_focus();
        return Ok(());
    }

    let menu = WebviewWindowBuilder::new(app, "preview-menu", WebviewUrl::App("index.html".into()))
        .title("视觉状态")
        .initialization_script(PREVIEW_MENU_FLAG_SCRIPT)
        .inner_size(width, height)
        .resizable(false)
        .decorations(false)
        .transparent(true)
        .shadow(true)
        .always_on_top(true)
        .skip_taskbar(true)
        .visible(false)
        .build()?;

    menu.set_position(Position::Physical(PhysicalPosition::new(
        final_x as i32,
        final_y as i32,
    )))?;
    menu.show()?;
    menu.set_focus()?;
    Ok(())
}
pub fn create_pet_window(app: &AppHandle, settings: &UiSettings) -> tauri::Result<WebviewWindow> {
    let (width, height) = WINDOW_SIZE;
    let window = WebviewWindowBuilder::new(app, "pet", WebviewUrl::App("index.html".into()))
        .title("DeepSeek 桌面小助手")
        .initialization_script(SUPPRESS_WEBVIEW_CONTEXT_MENU_SCRIPT)
        .inner_size(width, height)
        .min_inner_size(width, height)
        .max_inner_size(width, height)
        .resizable(false)
        .decorations(false)
        .transparent(true)
        .shadow(false)
        .always_on_top(false)
        .always_on_bottom(true)
        .skip_taskbar(true)
        .visible(false)
        .build()?;

    restore_window_position(&window, app, settings);
    if settings.visible {
        show_pet_window(&window);
    }
    Ok(window)
}

/// 显示时再次应用底层窗口层级，避免某些 Windows 场景下丢失。
pub fn show_pet_window(window: &WebviewWindow) {
    let _ = window.set_always_on_bottom(true);
    let _ = window.show();
}

fn logical_rect(monitor: &tauri::Monitor) -> LogicalRect {
    let size = monitor.size();
    let position = monitor.position();
    let scale = monitor.scale_factor();
    LogicalRect {
        x: position.x as f64 / scale,
        y: position.y as f64 / scale,
        width: size.width as f64 / scale,
        height: size.height as f64 / scale,
    }
}

pub fn monitor_infos(app: &AppHandle) -> Vec<MonitorInfo> {
    let Ok(monitors) = app.available_monitors() else {
        return Vec::new();
    };
    monitors
        .into_iter()
        .map(|monitor| MonitorInfo {
            name: monitor.name().cloned(),
            logical: logical_rect(&monitor),
            scale_factor: monitor.scale_factor(),
        })
        .collect()
}

fn primary_index(app: &AppHandle, monitors: &[MonitorInfo]) -> usize {
    let Ok(Some(primary)) = app.primary_monitor() else {
        return 0;
    };
    let primary_name = primary.name();
    let primary_position = primary.position();
    let primary_size = primary.size();
    monitors
        .iter()
        .position(|monitor| {
            monitor.name.as_ref() == primary_name
                && (monitor.logical.x * monitor.scale_factor - primary_position.x as f64).abs()
                    < 0.5
                && (monitor.logical.y * monitor.scale_factor - primary_position.y as f64).abs()
                    < 0.5
                && (monitor.logical.width * monitor.scale_factor - primary_size.width as f64).abs()
                    < 0.5
                && (monitor.logical.height * monitor.scale_factor - primary_size.height as f64)
                    .abs()
                    < 0.5
        })
        .unwrap_or(0)
}

/// 按保存的显示器与 DPI 恢复逻辑位置；显示器丢失或不可见时夹取到主屏。
pub fn restore_window_position(window: &WebviewWindow, app: &AppHandle, settings: &UiSettings) {
    let monitors = monitor_infos(app);
    let (x, y) = resolve_position(
        settings.position.as_ref(),
        &monitors,
        primary_index(app, &monitors),
        DEFAULT_MARGIN,
    );
    let _ = window.set_position(Position::Logical(LogicalPosition::new(x, y)));
}

/// 主屏右下方默认位置。
pub fn default_position(app: &AppHandle) -> (f64, f64) {
    let monitors = monitor_infos(app);
    resolve_position(
        None,
        &monitors,
        primary_index(app, &monitors),
        DEFAULT_MARGIN,
    )
}

/// 把当前窗口位置（含所在显示器与缩放）写回设置。
pub fn capture_current_position(window: &WebviewWindow, settings: &UiSettings) -> UiSettings {
    let mut updated = settings.clone();
    if let Ok(position) = window.outer_position() {
        let monitor = window.current_monitor().ok().flatten();
        let scale = monitor
            .as_ref()
            .map(tauri::Monitor::scale_factor)
            .unwrap_or(1.0);
        updated.position = Some(SavedPosition {
            x: position.x as f64 / scale,
            y: position.y as f64 / scale,
            monitor: monitor.and_then(|monitor| monitor.name().cloned()),
            scale_factor: scale,
        });
    }
    updated
}

/// 拖动结束防抖保存：最后一次移动后静默 600ms 才落盘。
pub struct PositionSaver {
    tx: mpsc::Sender<()>,
}

impl PositionSaver {
    pub fn spawn<F>(save: F) -> Self
    where
        F: Fn() + Send + 'static,
    {
        let (tx, rx) = mpsc::channel::<()>();
        thread::spawn(move || {
            loop {
                // 等待第一次移动通知。
                if rx.recv().is_err() {
                    break;
                }
                // 吸收移动期间的连续通知，直到静默 600ms。
                loop {
                    while rx.try_recv().is_ok() {}
                    match rx.recv_timeout(Duration::from_millis(600)) {
                        Ok(()) => continue,
                        Err(mpsc::RecvTimeoutError::Timeout) => break,
                        Err(mpsc::RecvTimeoutError::Disconnected) => return,
                    }
                }
                save();
            }
        });
        Self { tx }
    }

    pub fn notify(&self) {
        let _ = self.tx.send(());
    }
}
