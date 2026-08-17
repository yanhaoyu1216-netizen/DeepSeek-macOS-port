//! 通过 PID 只读查询进程创建时间，用于补足运行时长。
//!
//! 不读取进程环境变量、标准输入输出、文件句柄或凭据；
//! 权限最小化（Windows 使用 PROCESS_QUERY_LIMITED_INFORMATION，
//! macOS 使用 libproc 的 BSD 信息并只读取启动时间）。

use std::time::{Duration, SystemTime};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProcessTime {
    /// PID 仍存在且创建时间可读。
    Elapsed {
        pid: u32,
        started_at: SystemTime,
        elapsed: Duration,
    },
    /// PID 存在但创建时间不可读：省略运行时长。
    Unreadable { pid: u32 },
    /// PID 已消失：调用方应立即触发一次状态复查。
    Gone { pid: u32 },
    /// 当前平台不支持（非 Windows、非 macOS）：省略运行时长。
    Unsupported { pid: u32 },
}

pub fn query_process_started_at(pid: u32) -> ProcessTime {
    imp::query(pid)
}

#[cfg(target_os = "windows")]
mod imp {
    use super::*;
    use std::ffi::c_void;
    use std::io;
    use std::mem::MaybeUninit;

    #[repr(C)]
    struct FileTime {
        dw_low: u32,
        dw_high: u32,
    }

    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const STILL_ACTIVE: u32 = 259;
    const ERROR_INVALID_PARAMETER: i32 = 87;

    extern "system" {
        fn OpenProcess(
            dw_desired_access: u32,
            b_inherit_handle: i32,
            dw_process_id: u32,
        ) -> *mut c_void;
        fn GetProcessTimes(
            h_process: *mut c_void,
            lp_creation_time: *mut FileTime,
            lp_exit_time: *mut FileTime,
            lp_kernel_time: *mut FileTime,
            lp_user_time: *mut FileTime,
        ) -> i32;
        fn GetExitCodeProcess(h_process: *mut c_void, lp_exit_code: *mut u32) -> i32;
        fn CloseHandle(h_object: *mut c_void) -> i32;
    }

    pub fn query(pid: u32) -> ProcessTime {
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if handle.is_null() {
            let error = io::Error::last_os_error();
            return if error.raw_os_error() == Some(ERROR_INVALID_PARAMETER) {
                ProcessTime::Gone { pid }
            } else {
                ProcessTime::Unreadable { pid }
            };
        }

        let result = query_with_handle(handle, pid);
        unsafe { CloseHandle(handle) };
        result
    }

    fn query_with_handle(handle: *mut c_void, pid: u32) -> ProcessTime {
        let mut creation = MaybeUninit::<FileTime>::uninit();
        let mut exit = MaybeUninit::<FileTime>::uninit();
        let mut kernel = MaybeUninit::<FileTime>::uninit();
        let mut user = MaybeUninit::<FileTime>::uninit();
        let ok = unsafe {
            GetProcessTimes(
                handle,
                creation.as_mut_ptr(),
                exit.as_mut_ptr(),
                kernel.as_mut_ptr(),
                user.as_mut_ptr(),
            )
        };
        if ok == 0 {
            let error = io::Error::last_os_error();
            return if error.raw_os_error() == Some(ERROR_INVALID_PARAMETER) {
                ProcessTime::Gone { pid }
            } else {
                ProcessTime::Unreadable { pid }
            };
        }

        let mut exit_code: u32 = 0;
        let exit_ok = unsafe { GetExitCodeProcess(handle, &mut exit_code) };
        if exit_ok == 0 || exit_code != STILL_ACTIVE {
            return ProcessTime::Gone { pid };
        }

        let creation = unsafe { creation.assume_init() };
        let started_at = filetime_to_system_time(creation);
        let now = SystemTime::now();
        let elapsed = now.duration_since(started_at).unwrap_or(Duration::ZERO);
        ProcessTime::Elapsed {
            pid,
            started_at,
            elapsed,
        }
    }

    fn filetime_to_system_time(filetime: FileTime) -> SystemTime {
        let hundred_ns: u128 = (u128::from(filetime.dw_high) << 32) | u128::from(filetime.dw_low);
        const UNIX_EPOCH_FILETIME: u128 = 116_444_736_000_000_000;
        let since_unix = hundred_ns.saturating_sub(UNIX_EPOCH_FILETIME);
        let seconds = since_unix / 10_000_000;
        let nanos = ((since_unix % 10_000_000) as u32) * 100;
        SystemTime::UNIX_EPOCH + Duration::new(seconds as u64, nanos)
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use std::process::Command;
        use std::thread;

        fn spawn_short_lived_child() -> std::process::Child {
            Command::new("cmd")
                .args(["/C", "ping -n 3 127.0.0.1 >nul"])
                .spawn()
                .expect("spawn cmd child")
        }

        #[test]
        fn live_process_has_creation_time_and_elapsed() {
            let mut child = spawn_short_lived_child();
            let pid = child.id();
            let before = SystemTime::now();
            let result = query(pid);
            let after = SystemTime::now();
            match result {
                ProcessTime::Elapsed {
                    pid: actual_pid,
                    started_at,
                    elapsed,
                } => {
                    assert_eq!(actual_pid, pid);
                    assert!(started_at >= before, "创建时间不应晚于查询开始");
                    assert!(started_at <= after);
                    assert!(elapsed.as_secs() < 60);
                }
                other => panic!("expected Elapsed, got {other:?}"),
            }
            child.kill().ok();
            let _ = child.wait();
        }

        #[test]
        fn killed_process_is_gone() {
            let mut child = spawn_short_lived_child();
            let pid = child.id();
            child.kill().ok();
            let _ = child.wait();
            thread::sleep(Duration::from_millis(100));
            match query(pid) {
                ProcessTime::Gone { pid: actual } => assert_eq!(actual, pid),
                other => panic!("expected Gone, got {other:?}"),
            }
        }
    }
}

#[cfg(target_os = "macos")]
mod imp {
    use super::*;
    use std::ffi::c_void;
    use std::io;
    use std::mem::{size_of, MaybeUninit};

    const PROC_PIDTBSDINFO: i32 = 3;
    /// BSD 进程状态：僵尸进程（已终止、等待回收）。
    const SZOMB: u32 = 5;
    /// 系统中不存在该进程。
    const ESRCH: i32 = 3;

    /// `struct proc_bsdinfo`（来自 `<sys/proc_info.h>`）的镜像。
    ///
    /// 只读取 pid、status 与启动时间字段；其余字段仅用于匹配内核要求的
    /// 缓冲区布局，不读取进程凭据、文件句柄或命令行信息。
    #[repr(C)]
    #[allow(dead_code)]
    struct ProcBsdInfo {
        pbi_flags: u32,
        pbi_status: u32,
        pbi_xstatus: u32,
        pbi_pid: u32,
        pbi_ppid: u32,
        pbi_uid: u32,
        pbi_gid: u32,
        pbi_ruid: u32,
        pbi_rgid: u32,
        pbi_svuid: u32,
        pbi_svgid: u32,
        rfu_1: u32,
        pbi_comm: [i8; 16],
        pbi_name: [i8; 32],
        pbi_nfiles: u32,
        pbi_pgid: u32,
        pbi_pjobc: u32,
        e_tdev: u32,
        e_tpgid: u32,
        pbi_nice: i32,
        pbi_start_tvsec: u64,
        pbi_start_tvusec: u64,
    }

    extern "C" {
        fn proc_pidinfo(
            pid: i32,
            flavor: i32,
            arg: u64,
            buffer: *mut c_void,
            buffersize: i32,
        ) -> i32;
    }

    pub fn query(pid: u32) -> ProcessTime {
        if pid == 0 || pid > i32::MAX as u32 {
            return ProcessTime::Unreadable { pid };
        }

        let mut info = MaybeUninit::<ProcBsdInfo>::uninit();
        let expected_size = size_of::<ProcBsdInfo>() as i32;
        let written = unsafe {
            proc_pidinfo(
                pid as i32,
                PROC_PIDTBSDINFO,
                0,
                info.as_mut_ptr().cast::<c_void>(),
                expected_size,
            )
        };

        if written != expected_size {
            return match io::Error::last_os_error().raw_os_error() {
                Some(ESRCH) => ProcessTime::Gone { pid },
                _ => ProcessTime::Unreadable { pid },
            };
        }

        let info = unsafe { info.assume_init() };
        if info.pbi_pid != pid || info.pbi_start_tvsec == 0 || info.pbi_start_tvusec >= 1_000_000 {
            return ProcessTime::Unreadable { pid };
        }
        if info.pbi_status == SZOMB {
            return ProcessTime::Gone { pid };
        }

        let started_at = SystemTime::UNIX_EPOCH
            + Duration::new(info.pbi_start_tvsec, (info.pbi_start_tvusec as u32) * 1000);
        let now = SystemTime::now();
        let elapsed = now.duration_since(started_at).unwrap_or(Duration::ZERO);
        ProcessTime::Elapsed {
            pid,
            started_at,
            elapsed,
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use std::process::Command;
        use std::thread;

        fn spawn_short_lived_child() -> std::process::Child {
            Command::new("/bin/sleep")
                .arg("30")
                .spawn()
                .expect("spawn /bin/sleep child")
        }

        #[test]
        fn live_process_has_start_time_and_elapsed() {
            let mut child = spawn_short_lived_child();
            let pid = child.id();
            assert!(
                child.try_wait().expect("try_wait").is_none(),
                "child exited before query"
            );

            let result = query(pid);
            let now = SystemTime::now();
            match result {
                ProcessTime::Elapsed {
                    pid: actual_pid,
                    started_at,
                    elapsed,
                } => {
                    assert_eq!(actual_pid, pid);
                    assert!(started_at <= now, "创建时间不应晚于查询时间");
                    assert!(elapsed < Duration::from_secs(60), "运行时长异常");
                }
                other => panic!("expected Elapsed, got {other:?}"),
            }

            child.kill().ok();
            let _ = child.wait();
        }

        #[test]
        fn killed_process_is_gone() {
            let mut child = spawn_short_lived_child();
            let pid = child.id();
            child.kill().ok();
            let _ = child.wait();
            thread::sleep(Duration::from_millis(100));

            match query(pid) {
                ProcessTime::Gone { pid: actual } => assert_eq!(actual, pid),
                other => panic!("expected Gone, got {other:?}"),
            }
        }
    }
}

#[cfg(not(any(target_os = "windows", target_os = "macos")))]
mod imp {
    use super::*;

    pub fn query(pid: u32) -> ProcessTime {
        ProcessTime::Unsupported { pid }
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn non_windows_is_unsupported() {
            assert_eq!(query(1), ProcessTime::Unsupported { pid: 1 });
        }
    }
}
