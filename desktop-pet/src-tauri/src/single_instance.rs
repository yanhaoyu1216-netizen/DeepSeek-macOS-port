//! 单实例保护：同一登录会话中只允许一个鲸鱼娘进程。
//!
//! 平台策略：
//! - Windows：命名内核互斥锁（`CreateMutexW`）；句柄随 guard 存活，进程退出或崩溃时由内核释放。
//! - macOS：`flock` 会话级锁文件，放在 `$TMPDIR` 下按 uid 隔离的目录；锁由内核在进程退出/崩溃时
//!   自动释放，不依赖 pid 内容。
//! - 其它平台：显式可编译降级实现（不强制单实例），见下方注释。

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::thread;
use std::time::{Duration, Instant};

const INSTANCE_NAME: &str = "Local\\DeepSeekDesktopPet-7E3F8849";

pub enum AcquireResult {
    Primary(InstanceGuard),
    AlreadyRunning,
}

/// 互斥锁在 guard 存活期间保持；应用退出时由 Drop 自动释放。
pub struct InstanceGuard {
    #[cfg(target_os = "windows")]
    handle: *mut std::ffi::c_void,
    #[cfg(target_os = "macos")]
    file: std::fs::File,
}

#[cfg(target_os = "windows")]
mod platform {
    use super::{AcquireResult, InstanceGuard};
    use std::ffi::{c_void, OsStr};
    use std::io;
    use std::iter;
    use std::os::windows::ffi::OsStrExt;

    const ERROR_ALREADY_EXISTS: u32 = 183;

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateMutexW(
            attributes: *const c_void,
            initial_owner: i32,
            name: *const u16,
        ) -> *mut c_void;
        fn GetLastError() -> u32;
        fn CloseHandle(handle: *mut c_void) -> i32;
    }

    pub fn acquire(name: &str) -> io::Result<AcquireResult> {
        let wide_name: Vec<u16> = OsStr::new(name)
            .encode_wide()
            .chain(iter::once(0))
            .collect();
        let handle = unsafe { CreateMutexW(std::ptr::null(), 0, wide_name.as_ptr()) };
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }
        if unsafe { GetLastError() } == ERROR_ALREADY_EXISTS {
            unsafe { CloseHandle(handle) };
            return Ok(AcquireResult::AlreadyRunning);
        }
        Ok(AcquireResult::Primary(InstanceGuard { handle }))
    }

    impl Drop for InstanceGuard {
        fn drop(&mut self) {
            unsafe { CloseHandle(self.handle) };
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn rejects_a_second_instance_in_the_same_session() {
            let name = format!("Local\\DeepSeekDesktopPet-test-{}", std::process::id());
            let first = acquire(&name).expect("first acquire should succeed");
            assert!(matches!(first, AcquireResult::Primary(_)));
            assert!(matches!(
                acquire(&name).expect("second acquire should not error"),
                AcquireResult::AlreadyRunning
            ));
        }
    }
}

#[cfg(target_os = "macos")]
mod platform {
    use super::{AcquireResult, InstanceGuard};
    use std::fs::{self, OpenOptions};
    use std::io;
    use std::os::unix::fs::OpenOptionsExt;
    use std::os::unix::io::AsRawFd;
    use std::path::PathBuf;

    // macOS `<sys/file.h>` 中的 flock 操作码（避免引入 libc crate）。
    const LOCK_EX: i32 = 2;
    const LOCK_NB: i32 = 4;
    const LOCK_UN: i32 = 8;
    // macOS 上 EWOULDBLOCK == EAGAIN == 35。
    const EWOULDBLOCK: i32 = 35;

    extern "C" {
        // 进程崩溃或退出时，内核会自动释放该进程持有的 flock 锁。
        fn flock(fd: i32, operation: i32) -> i32;
        // 把锁目录按 uid 隔离，确保即使多个用户共享同一个 TMPDIR 也不会互相影响。
        fn getuid() -> u32;
        // 给锁 fd 打 FD_CLOEXEC：自检更新用 Command::spawn 拉起新实例时，
        // exec 后新进程不会继承锁 fd，否则新实例永远拿不到单实例锁。
        fn fcntl(fd: i32, cmd: i32, arg: i32) -> i32;
    }

    // macOS <fcntl.h> 常量。
    const F_SETFD: i32 = 2;
    const FD_CLOEXEC: i32 = 1;

    /// 把任意实例名编码为十六进制，保证文件系统安全且名称唯一。
    fn hex_name(name: &str) -> String {
        const HEX: &[u8; 16] = b"0123456789abcdef";
        let mut out = String::with_capacity(name.len() * 2);
        for &byte in name.as_bytes() {
            out.push(HEX[(byte >> 4) as usize] as char);
            out.push(HEX[(byte & 0x0f) as usize] as char);
        }
        out
    }

    /// 锁文件路径：`$TMPDIR` 在 macOS 上按登录会话隔离，再叠加 uid 子目录。
    /// 锁文件本身只是 `flock` 的锚点，不写入 pid，也不参与判定。
    fn lock_path(name: &str) -> PathBuf {
        let uid = unsafe { getuid() };
        std::env::temp_dir()
            .join(format!("deepseek-desktop-pet-locks-{uid}"))
            .join(format!("{}.lock", hex_name(name)))
    }

    pub fn acquire(name: &str) -> io::Result<AcquireResult> {
        let path = lock_path(name);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .mode(0o600)
            .open(&path)?;

        // 锁 fd 不得在 exec 后被子进程继承（见 fcntl 声明处注释）。
        unsafe {
            fcntl(file.as_raw_fd(), F_SETFD, FD_CLOEXEC);
        }

        match unsafe { flock(file.as_raw_fd(), LOCK_EX | LOCK_NB) } {
            0 => Ok(AcquireResult::Primary(InstanceGuard { file })),
            _ => {
                let error = io::Error::last_os_error();
                if error.raw_os_error() == Some(EWOULDBLOCK) {
                    Ok(AcquireResult::AlreadyRunning)
                } else {
                    Err(error)
                }
            }
        }
    }

    impl Drop for InstanceGuard {
        fn drop(&mut self) {
            // 显式解锁；即使这里失败，File 关闭时内核也会释放锁。
            unsafe {
                flock(self.file.as_raw_fd(), LOCK_UN);
            }
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use std::path::Path;

        fn unique_name() -> String {
            let nanos = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|duration| duration.as_nanos())
                .unwrap_or(0);
            format!(
                "DeepSeekDesktopPet-macos-test-{}-{nanos}",
                std::process::id()
            )
        }

        /// 只清理测试自己创建的临时锁文件，不触碰任何用户真实目录。
        fn cleanup(path: &Path) {
            let _ = fs::remove_file(path);
            if let Some(parent) = path.parent() {
                let _ = fs::remove_dir(parent);
            }
        }

        #[test]
        fn first_acquire_succeeds_second_is_rejected_and_release_allows_reacquire() {
            let name = unique_name();
            let path = lock_path(&name);

            let first = acquire(&name).expect("first acquire should succeed");
            assert!(matches!(first, AcquireResult::Primary(_)));

            let second = acquire(&name).expect("second acquire should not error");
            assert!(matches!(second, AcquireResult::AlreadyRunning));

            drop(first);
            let third = acquire(&name).expect("reacquire after drop should succeed");
            assert!(matches!(third, AcquireResult::Primary(_)));
            drop(third);

            cleanup(&path);
        }
    }
}

/// 其它非 Windows/macOS 平台的显式可编译降级实现。
///
/// 这里不做单实例强制（直接返回 Primary），避免在缺少相应内核原语的平台上
/// 引入错误行为；需要时可在对应平台接入与 macOS 相同的 `flock` 方案。
#[cfg(not(any(target_os = "windows", target_os = "macos")))]
mod platform {
    use super::{AcquireResult, InstanceGuard};
    use std::io;

    pub fn acquire(_name: &str) -> io::Result<AcquireResult> {
        Ok(AcquireResult::Primary(InstanceGuard {}))
    }
}

pub fn acquire() -> io::Result<AcquireResult> {
    platform::acquire(INSTANCE_NAME)
}

/// 退出请求信号文件（放在临时目录，两个平台一致）。
fn signal_path() -> PathBuf {
    std::env::temp_dir().join("DeepSeekDesktopPet-quit-7E3F8849.request")
}

/// 安装/更新场景：新实例发现旧实例在运行时，写退出信号并等待其
/// 释放单实例锁（旧实例检测到信号后正常退出、保存状态）。
/// 返回接管到的锁 guard；超时未获锁返回 None（放弃启动）。
pub fn request_quit_and_wait(timeout: Duration) -> Option<InstanceGuard> {
    request_quit_and_wait_for(INSTANCE_NAME, &signal_path(), timeout)
}

fn request_quit_and_wait_for(
    name: &str,
    signal: &Path,
    timeout: Duration,
) -> Option<InstanceGuard> {
    let _ = fs::write(signal, b"quit");
    let deadline = Instant::now() + timeout;
    loop {
        if let Ok(AcquireResult::Primary(guard)) = platform::acquire(name) {
            // 新实例已接管；必须在启动自己的 quit watcher 前清除自己写的信号，
            // 否则旧实例来不及清理时，新实例会把自己误判为待退出实例。
            let _ = fs::remove_file(signal);
            return Some(guard);
        }
        if Instant::now() >= deadline {
            let _ = fs::remove_file(signal);
            return None;
        }
        thread::sleep(Duration::from_millis(200));
    }
}

/// 旧实例：是否收到退出请求（新版本已启动，准备接管）。
pub fn quit_requested() -> bool {
    signal_path().exists()
}

/// 清除退出请求信号。
pub fn clear_quit_request() {
    let _ = fs::remove_file(signal_path());
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quit_request_waits_for_old_instance_to_release() {
        // 模拟旧实例：持有锁，收到信号后释放。
        let name = format!("DeepSeekDesktopPet-request-test-{}", std::process::id());
        let signal = std::env::temp_dir().join(format!(
            "DeepSeekDesktopPet-quit-test-{}.request",
            std::process::id()
        ));
        let first = platform::acquire(&name).expect("first acquire should succeed");
        let watcher_signal = signal.clone();
        let watcher = std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(5);
            while !watcher_signal.exists() {
                if Instant::now() >= deadline {
                    return;
                }
                thread::sleep(Duration::from_millis(20));
            }
            drop(first);
        });
        let guard = request_quit_and_wait_for(&name, &signal, Duration::from_secs(5));
        assert!(
            guard.is_some(),
            "should acquire lock after old instance exits"
        );
        assert!(
            !signal.exists(),
            "new owner must clear its own quit request before starting watchers"
        );
        watcher.join().ok();
        drop(guard);
        let _ = fs::remove_file(&signal);
    }
}
