//! 轮询器：每 2 秒读取一次状态，PID 消失时立即复查。

use crate::process_time::{self, ProcessTime};
use crate::status_source::{self, ProcessIdentity, SourceResult, StatusError};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, SystemTime};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DisconnectReason {
    Timeout,
    Unavailable,
    Invalid,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PolledStatus {
    Working {
        process: ProcessIdentity,
        task_name: Option<String>,
        elapsed: Option<Duration>,
    },
    Resting,
    Disconnected {
        reason: DisconnectReason,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorkerSnapshot {
    pub fetched_at: SystemTime,
    pub status: PolledStatus,
}

/// 执行一次完整轮询：读取状态 + 查询创建时间；PID 消失时立即复查。
pub fn poll_once() -> WorkerSnapshot {
    classify(
        status_source::fetch_status(),
        process_time::query_process_started_at,
        status_source::fetch_status,
    )
}

fn classify(
    first: Result<SourceResult, StatusError>,
    query: impl Fn(u32) -> ProcessTime,
    refetch: impl Fn() -> Result<SourceResult, StatusError>,
) -> WorkerSnapshot {
    let fetched_at = SystemTime::now();
    let status = match first {
        Ok(SourceResult::Working { process, task_hint }) => {
            classify_working(process, task_hint, &query, &refetch)
        }
        Ok(SourceResult::Resting) => PolledStatus::Resting,
        Err(error) => PolledStatus::Disconnected {
            reason: error.into(),
        },
    };
    WorkerSnapshot { fetched_at, status }
}

/// 工作态分类：统一无 PID 任务直接工作并隐藏运行时长；真实 PID 查询创建
/// 时间，PID 消失时立即复查一次。
fn classify_working(
    process: ProcessIdentity,
    task_hint: Option<String>,
    query: &impl Fn(u32) -> ProcessTime,
    refetch: &impl Fn() -> Result<SourceResult, StatusError>,
) -> PolledStatus {
    let ProcessIdentity::Pid(pid) = process else {
        // v1 统一任务明确没有可验证 PID：不得查询进程时间，直接进入工作态
        // 并隐藏运行时长；跨层标记为 hasProcessPid=false，不暴露伪 PID。
        return PolledStatus::Working {
            process: ProcessIdentity::UnifiedNoPid,
            task_name: task_hint,
            elapsed: None,
        };
    };
    match query(pid) {
        ProcessTime::Elapsed { elapsed, .. } => PolledStatus::Working {
            process: ProcessIdentity::Pid(pid),
            task_name: task_hint,
            elapsed: Some(elapsed),
        },
        ProcessTime::Unreadable { .. } | ProcessTime::Unsupported { .. } => {
            // 创建时间不可读：工作态仍成立，但隐藏运行时长。
            PolledStatus::Working {
                process: ProcessIdentity::Pid(pid),
                task_name: task_hint,
                elapsed: None,
            }
        }
        ProcessTime::Gone { .. } => match refetch() {
            Ok(SourceResult::Working {
                process: next_process,
                task_hint: next_hint,
            }) => match next_process {
                // 复查后变为统一无 PID 任务：直接工作，隐藏运行时长。
                ProcessIdentity::UnifiedNoPid => PolledStatus::Working {
                    process: ProcessIdentity::UnifiedNoPid,
                    task_name: next_hint,
                    elapsed: None,
                },
                ProcessIdentity::Pid(next_pid) => match query(next_pid) {
                    ProcessTime::Elapsed { elapsed, .. } => PolledStatus::Working {
                        process: ProcessIdentity::Pid(next_pid),
                        task_name: next_hint,
                        elapsed: Some(elapsed),
                    },
                    // 复查后创建时间仍不可读/进程已消失：只复查一次，工作态
                    // 仍成立，但隐藏运行时长，不再无限重试。
                    _ => PolledStatus::Working {
                        process: ProcessIdentity::Pid(next_pid),
                        task_name: next_hint,
                        elapsed: None,
                    },
                },
            },
            Ok(SourceResult::Resting) => PolledStatus::Resting,
            Err(error) => PolledStatus::Disconnected {
                reason: error.into(),
            },
        },
    }
}

impl From<StatusError> for DisconnectReason {
    fn from(error: StatusError) -> Self {
        match error {
            StatusError::Timeout => DisconnectReason::Timeout,
            StatusError::Unavailable => DisconnectReason::Unavailable,
            StatusError::Invalid => DisconnectReason::Invalid,
        }
    }
}

pub struct StatusPoller {
    stop: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
    latest: Arc<Mutex<Option<WorkerSnapshot>>>,
    failures: Arc<AtomicU32>,
}

/// 连续失败多少次才真正进入断线态。
///
/// Monitor 的单线程 HTTP 服务在做余额刷新等同步网络操作时，状态请求
/// 可能短暂变慢/超时（实测可达 1s+，超过本客户端 1s 请求超时）。单次
/// 失败立即断线会让桌面宠物频繁闪灰，因此容忍少量连续失败，只有
/// Monitor 持续不可达时才显示断线。
pub const MAX_CONSECUTIVE_FAILURES: u32 = 3;

impl StatusPoller {
    pub fn spawn() -> Self {
        let stop = Arc::new(AtomicBool::new(false));
        let latest = Arc::new(Mutex::new(None));
        let failures = Arc::new(AtomicU32::new(0));
        let last_ok = Arc::new(Mutex::new(None));
        let thread_stop = Arc::clone(&stop);
        let thread_latest = Arc::clone(&latest);
        let thread_failures = Arc::clone(&failures);
        let thread_last_ok = Arc::clone(&last_ok);
        let handle = thread::spawn(move || {
            let interval = status_source::POLL_INTERVAL;
            let step = Duration::from_millis(50);
            let steps = (interval.as_millis() / u128::from(step.as_millis())).max(1) as u64;
            while !thread_stop.load(Ordering::Relaxed) {
                let snapshot = poll_once();
                match &snapshot.status {
                    PolledStatus::Disconnected { .. } => {
                        let count = thread_failures.fetch_add(1, Ordering::Relaxed) + 1;
                        if count < MAX_CONSECUTIVE_FAILURES {
                            // Monitor 短暂阻塞：保留上一个有效状态，不闪灰。
                            let kept = thread_last_ok.lock().ok().and_then(|guard| guard.clone());
                            if let Ok(mut latest) = thread_latest.lock() {
                                *latest = kept.or(Some(snapshot));
                            }
                        } else if let Ok(mut latest) = thread_latest.lock() {
                            *latest = Some(snapshot);
                        }
                    }
                    _ => {
                        thread_failures.store(0, Ordering::Relaxed);
                        if let Ok(mut ok) = thread_last_ok.lock() {
                            *ok = Some(snapshot.clone());
                        }
                        if let Ok(mut latest) = thread_latest.lock() {
                            *latest = Some(snapshot);
                        }
                    }
                }
                for _ in 0..steps {
                    if thread_stop.load(Ordering::Relaxed) {
                        break;
                    }
                    thread::sleep(step);
                }
            }
        });
        Self {
            stop,
            handle: Some(handle),
            latest,
            failures,
        }
    }

    pub fn latest(&self) -> Option<WorkerSnapshot> {
        self.latest.lock().ok().and_then(|guard| guard.clone())
    }

    /// 当前连续失败次数（测试与诊断用）。
    pub fn consecutive_failures(&self) -> u32 {
        self.failures.load(Ordering::Relaxed)
    }

    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for StatusPoller {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::process_time::ProcessTime;
    use crate::status_source::ProcessIdentity;
    use crate::status_source::SourceResult;

    fn working(pid: u32, hint: Option<&str>) -> Result<SourceResult, StatusError> {
        Ok(SourceResult::Working {
            process: ProcessIdentity::Pid(pid),
            task_hint: hint.map(str::to_string),
        })
    }

    fn v1_working(hint: Option<&str>) -> Result<SourceResult, StatusError> {
        Ok(SourceResult::Working {
            process: ProcessIdentity::UnifiedNoPid,
            task_hint: hint.map(str::to_string),
        })
    }

    #[test]
    fn working_with_elapsed_keeps_runtime() {
        let snapshot = classify(
            working(42, Some("任务")),
            |_| ProcessTime::Elapsed {
                pid: 42,
                started_at: SystemTime::now(),
                elapsed: Duration::from_secs(9),
            },
            || unreachable!("不应复查"),
        );
        assert_eq!(
            snapshot.status,
            PolledStatus::Working {
                process: ProcessIdentity::Pid(42),
                task_name: Some("任务".to_string()),
                elapsed: Some(Duration::from_secs(9)),
            }
        );
    }

    #[test]
    fn unreadable_creation_time_hides_runtime() {
        let snapshot = classify(
            working(42, None),
            |_| ProcessTime::Unreadable { pid: 42 },
            || unreachable!("不应复查"),
        );
        assert_eq!(
            snapshot.status,
            PolledStatus::Working {
                process: ProcessIdentity::Pid(42),
                task_name: None,
                elapsed: None,
            }
        );
    }

    #[test]
    fn gone_pid_triggers_immediate_recheck() {
        let resting = classify(
            working(42, Some("旧任务")),
            |_| ProcessTime::Gone { pid: 42 },
            || Ok(SourceResult::Resting),
        );
        assert_eq!(resting.status, PolledStatus::Resting);

        let still_working = classify(
            working(42, Some("旧任务")),
            |_| ProcessTime::Gone { pid: 42 },
            || working(43, Some("新任务")),
        );
        assert_eq!(
            still_working.status,
            PolledStatus::Working {
                process: ProcessIdentity::Pid(43),
                task_name: Some("新任务".to_string()),
                elapsed: None,
            }
        );

        let failed = classify(
            working(42, Some("旧任务")),
            |_| ProcessTime::Gone { pid: 42 },
            || Err(StatusError::Timeout),
        );
        assert_eq!(
            failed.status,
            PolledStatus::Disconnected {
                reason: DisconnectReason::Timeout,
            }
        );
    }

    #[test]
    fn resting_and_errors_map_to_resting_and_disconnected() {
        let resting = classify(
            Ok(SourceResult::Resting),
            |_| unreachable!(),
            || unreachable!(),
        );
        assert_eq!(resting.status, PolledStatus::Resting);

        for (error, reason) in [
            (StatusError::Timeout, DisconnectReason::Timeout),
            (StatusError::Unavailable, DisconnectReason::Unavailable),
            (StatusError::Invalid, DisconnectReason::Invalid),
        ] {
            let snapshot = classify(Err(error), |_| unreachable!(), || unreachable!());
            assert_eq!(snapshot.status, PolledStatus::Disconnected { reason });
        }
    }

    #[test]
    fn unified_no_pid_working_skips_process_query() {
        let snapshot = classify(
            v1_working(Some("v1 任务")),
            |_| panic!("统一无 PID 工作态不得查询进程时间"),
            || unreachable!("不应复查"),
        );
        assert_eq!(
            snapshot.status,
            PolledStatus::Working {
                process: ProcessIdentity::UnifiedNoPid,
                task_name: Some("v1 任务".to_string()),
                elapsed: None,
            }
        );
        let PolledStatus::Working { process, .. } = snapshot.status else {
            panic!("expected working");
        };
        assert_eq!(process.pid(), None, "统一无 PID 工作态不得暴露伪 PID");
    }

    #[test]
    fn unified_no_pid_after_gone_recheck_skips_process_query() {
        let snapshot = classify(
            working(42, Some("旧任务")),
            |_| ProcessTime::Gone { pid: 42 },
            || v1_working(Some("v1 新任务")),
        );
        assert_eq!(
            snapshot.status,
            PolledStatus::Working {
                process: ProcessIdentity::UnifiedNoPid,
                task_name: Some("v1 新任务".to_string()),
                elapsed: None,
            }
        );
    }

    #[test]
    fn poller_reports_latest_and_stops() {
        let mut poller = StatusPoller::spawn();
        let latest = poller.latest();
        assert!(
            latest.is_none() || matches!(latest.unwrap().status, PolledStatus::Disconnected { .. })
        );
        poller.stop();
    }
}
