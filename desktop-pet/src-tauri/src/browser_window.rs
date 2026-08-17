//! 既有 Monitor 浏览器窗口的恢复与前台激活（Windows）。
//!
//! 只在角色双击且 `/api/monitor-presence` 返回在线时调用：
//! 枚举系统顶层窗口，找到标题包含 `DeepSeek Worker Monitor` 的既有浏览器窗口，
//! 恢复（若最小化）并激活到前台；找不到或激活失败时由调用方回退为默认浏览器打开。
//!
//! 该模块只做窗口层操作：不读取网页内容、不携带凭据、不调用任何远程接口。

/// 与 Monitor 页面标题一致的固定子串；不接受任何用户输入。
#[cfg(any(target_os = "windows", test))]
pub const MONITOR_TITLE_SUBSTR: &str = "DeepSeek Worker Monitor";

/// 浏览器窗口标题是否指向 Worker Monitor 页面（忽略大小写、包含匹配）。
#[cfg(any(target_os = "windows", test))]
pub fn title_matches(title: &str) -> bool {
    title
        .to_ascii_lowercase()
        .contains(&MONITOR_TITLE_SUBSTR.to_ascii_lowercase())
}

/// 双击后的打开决策：Monitor 页面在线且既有窗口恢复成功时不新开页面，
/// 其余情况（离线、检测失败、找不到窗口、恢复失败）都回退为打开 URL。
pub fn should_open_new_page(presence_open: bool, restored: bool) -> bool {
    !presence_open || !restored
}

#[cfg(target_os = "windows")]
mod platform {
    use super::title_matches;
    use std::ffi::c_void;
    use std::os::raw::c_int;

    const SW_RESTORE: c_int = 9;

    #[link(name = "user32")]
    extern "system" {
        fn EnumWindows(
            callback: unsafe extern "system" fn(*mut c_void, *mut c_void) -> c_int,
            lparam: *mut c_void,
        ) -> c_int;
        fn GetWindowTextLengthW(hwnd: *mut c_void) -> c_int;
        fn GetWindowTextW(hwnd: *mut c_void, text: *mut u16, max_count: c_int) -> c_int;
        fn ShowWindow(hwnd: *mut c_void, command: c_int) -> c_int;
        fn SetForegroundWindow(hwnd: *mut c_void) -> c_int;
    }

    /// 找到标题匹配的既有顶层窗口；找不到返回 `None`。
    fn find_monitor_window() -> Option<*mut c_void> {
        let mut found: Option<*mut c_void> = None;
        unsafe {
            EnumWindows(
                enum_window_proc,
                (&mut found as *mut Option<*mut c_void>).cast(),
            );
        }
        found
    }

    unsafe extern "system" fn enum_window_proc(hwnd: *mut c_void, lparam: *mut c_void) -> c_int {
        let found = &mut *(lparam as *mut Option<*mut c_void>);
        if let Some(title) = read_window_title(hwnd) {
            if title_matches(&title) {
                *found = Some(hwnd);
                // 停止枚举：已有窗口可以复用，不需要更多候选。
                return 0;
            }
        }
        1
    }

    unsafe fn read_window_title(hwnd: *mut c_void) -> Option<String> {
        let length = GetWindowTextLengthW(hwnd);
        if length <= 0 {
            return None;
        }
        let mut buffer = vec![0u16; length as usize + 1];
        let written = GetWindowTextW(hwnd, buffer.as_mut_ptr(), buffer.len() as c_int);
        if written <= 0 {
            return None;
        }
        buffer.truncate(written as usize);
        Some(String::from_utf16_lossy(&buffer))
    }

    /// 恢复并激活已存在的 Monitor 窗口；只有“找到窗口且激活成功”才算成功。
    pub fn restore_monitor_window() -> bool {
        let Some(hwnd) = find_monitor_window() else {
            return false;
        };
        unsafe {
            // 最小化/被遮挡时先恢复为正常状态；随后激活到前台。
            ShowWindow(hwnd, SW_RESTORE);
            SetForegroundWindow(hwnd) != 0
        }
    }
}

#[cfg(not(target_os = "windows"))]
mod platform {
    /// 非 Windows 平台没有窗口层复用能力，统一回退为打开 URL。
    pub fn restore_monitor_window() -> bool {
        false
    }
}

pub use platform::restore_monitor_window;

#[cfg(test)]
mod tests {
    use super::{should_open_new_page, title_matches};

    #[test]
    fn matches_monitor_titles_ignoring_browser_suffix() {
        assert!(title_matches("DeepSeek Worker Monitor"));
        assert!(title_matches("DeepSeek Worker Monitor - Google Chrome"));
        assert!(title_matches("DeepSeek Worker Monitor - Microsoft Edge"));
        assert!(title_matches("deepseek worker monitor - firefox"));
    }

    #[test]
    fn rejects_unrelated_window_titles() {
        assert!(!title_matches("DeepSeek 桌面小助手"));
        assert!(!title_matches("Worker Monitor"));
        assert!(!title_matches(""));
    }

    #[test]
    fn opens_new_page_unless_presence_and_restore_both_succeed() {
        // 在线且恢复成功：不新开页面。
        assert!(!should_open_new_page(true, true));
        // 在线但恢复失败（找不到窗口/激活失败）：回退打开。
        assert!(should_open_new_page(true, false));
        // 页面不在线或检测失败：回退打开，与恢复结果无关。
        assert!(should_open_new_page(false, true));
        assert!(should_open_new_page(false, false));
    }
}
