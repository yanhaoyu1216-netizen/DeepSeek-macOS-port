//! 安装/更新时的旧实例退出与新版接管。

use std::time::Duration;

use tauri::AppHandle;

use crate::{quit, single_instance};

/// 启动退出信号与二进制替换监听。
pub(crate) fn spawn(app: &AppHandle) {
    spawn_quit_request_watcher(app.clone());
    spawn_binary_replacement_watcher(app.clone());
}

fn spawn_quit_request_watcher(app: AppHandle) {
    std::thread::spawn(move || loop {
        if single_instance::quit_requested() {
            let _ = single_instance::clear_quit_request();
            quit(&app);
            return;
        }
        std::thread::sleep(Duration::from_secs(1));
    });
}

fn spawn_binary_replacement_watcher(app: AppHandle) {
    let binary_path = std::env::current_exe().ok();
    let binary_snapshot = binary_path.as_ref().and_then(|path| {
        std::fs::metadata(path)
            .ok()
            .map(|meta| (meta.modified().ok(), meta.len()))
    });

    std::thread::spawn(move || {
        let (Some(path), Some((mtime, len))) = (binary_path, binary_snapshot) else {
            return;
        };
        loop {
            std::thread::sleep(Duration::from_secs(15));
            let current = std::fs::metadata(&path)
                .ok()
                .map(|meta| (meta.modified().ok(), meta.len()));
            if current != Some((mtime, len)) {
                eprintln!("binary replaced by a new build; relaunching");
                // 先拉起新实例（新实例会等待我们释放单实例锁），
                // 再正常退出保存状态。
                let _ = std::process::Command::new(&path).spawn();
                std::thread::sleep(Duration::from_millis(500));
                quit(&app);
                return;
            }
        }
    });
}
