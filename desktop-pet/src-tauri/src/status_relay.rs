//! Worker 状态到前端/托盘的事件中继。

use std::sync::atomic::Ordering;
use std::time::Duration;

use deepseek_pet_core::{
    DisconnectReason, PolledStatus, ProcessIdentity, StatusPoller, WorkerSnapshot,
};
use tauri::{AppHandle, Emitter, Manager};

use crate::{tray, AppState, STATUS_EVENT};

/// 把核心快照转换为前端事件负载（仅含过滤后的字段，不含任何凭据）。
pub(crate) fn snapshot_to_event(snapshot: &WorkerSnapshot) -> serde_json::Value {
    match &snapshot.status {
        PolledStatus::Working {
            process,
            task_name,
            elapsed,
        } => {
            let started_at_ms = elapsed.and_then(|duration| {
                snapshot
                    .fetched_at
                    .duration_since(std::time::UNIX_EPOCH)
                    .ok()
                    .map(|since_epoch| {
                        (since_epoch.as_millis() as u64).saturating_sub(duration.as_millis() as u64)
                    })
            });
            // 跨 Rust -> TS 白名单标记：真实进程为 true 并携带正整数 PID；
            // 统一状态源明确无 PID 时为 false，且不暴露任何伪 PID 字段。
            let mut payload = serde_json::Map::new();
            payload.insert(
                "kind".to_string(),
                serde_json::Value::String("working".to_string()),
            );
            let (has_process_pid, pid) = match process {
                ProcessIdentity::UnifiedNoPid => (false, None),
                ProcessIdentity::Pid(pid) => (true, Some(*pid)),
            };
            payload.insert(
                "hasProcessPid".to_string(),
                serde_json::Value::Bool(has_process_pid),
            );
            if let Some(pid) = pid {
                payload.insert("pid".to_string(), serde_json::json!(pid));
            }
            // 可选字段缺失时整体省略，避免用 null 冒充“未知时长/未知任务名”。
            if let Some(task_name) = task_name {
                payload.insert("taskName".to_string(), serde_json::json!(task_name));
            }
            if let Some(started_at_ms) = started_at_ms {
                payload.insert("startedAtMs".to_string(), serde_json::json!(started_at_ms));
            }
            if let Some(elapsed_ms) = elapsed.map(|duration| duration.as_millis() as u64) {
                payload.insert("elapsedMs".to_string(), serde_json::json!(elapsed_ms));
            }
            serde_json::Value::Object(payload)
        }
        PolledStatus::Resting => serde_json::json!({ "kind": "resting" }),
        PolledStatus::Disconnected { reason } => serde_json::json!({
            "kind": "disconnected",
            "reason": match reason {
                DisconnectReason::Timeout => "timeout",
                DisconnectReason::Unavailable => "unavailable",
                DisconnectReason::Invalid => "invalid",
            },
        }),
    }
}

fn tray_tooltip(status: &PolledStatus) -> String {
    let label = match status {
        PolledStatus::Working { .. } => "工作",
        PolledStatus::Resting => "休息",
        PolledStatus::Disconnected { .. } => "断线",
    };
    format!("DeepSeek 桌面小助手 · {label}")
}

/// 启动状态中继线程：新快照推送给前端，并更新托盘粗粒度状态。
pub(crate) fn spawn(app: AppHandle) {
    std::thread::spawn(move || relay_worker(app));
}

fn relay_worker(app: AppHandle) {
    let mut last: Option<WorkerSnapshot> = None;
    loop {
        if app.state::<AppState>().quitting.load(Ordering::Relaxed) {
            break;
        }
        let snapshot = app
            .state::<AppState>()
            .poller
            .lock()
            .ok()
            .and_then(|guard| guard.as_ref().and_then(StatusPoller::latest));
        if let Some(snapshot) = snapshot {
            let is_new = last.as_ref() != Some(&snapshot);
            if is_new {
                let payload = snapshot_to_event(&snapshot);
                let _ = app.emit(STATUS_EVENT, payload);
                if let Some(icon) = app.tray_by_id(tray::TRAY_ID) {
                    let _ = icon.set_tooltip(Some(tray_tooltip(&snapshot.status)));
                }
                last = Some(snapshot);
            }
        }
        std::thread::sleep(Duration::from_millis(200));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, SystemTime};

    fn snapshot(status: PolledStatus) -> WorkerSnapshot {
        WorkerSnapshot {
            fetched_at: SystemTime::now(),
            status,
        }
    }

    fn object(value: &serde_json::Value) -> &serde_json::Map<String, serde_json::Value> {
        value.as_object().expect("事件负载必须是 JSON 对象")
    }

    #[test]
    fn v1_no_pid_working_event_has_explicit_marker_without_fake_pid() {
        let value = snapshot_to_event(&snapshot(PolledStatus::Working {
            process: ProcessIdentity::UnifiedNoPid,
            task_name: Some("统一任务".to_string()),
            elapsed: None,
        }));
        let payload = object(&value);
        assert_eq!(
            payload.get("kind").and_then(|v| v.as_str()),
            Some("working")
        );
        assert_eq!(
            payload.get("hasProcessPid").and_then(|v| v.as_bool()),
            Some(false),
            "统一无 PID 工作快照必须显式标记 hasProcessPid=false"
        );
        assert!(
            !payload.contains_key("pid"),
            "统一无 PID 工作快照不得暴露伪 PID"
        );
        assert_eq!(
            payload.get("taskName").and_then(|v| v.as_str()),
            Some("统一任务")
        );
        assert!(
            !payload.contains_key("startedAtMs") && !payload.contains_key("elapsedMs"),
            "无 PID 工作快照不得伪造运行时长"
        );
    }

    #[test]
    fn real_pid_working_event_has_marker_and_positive_pid() {
        let value = snapshot_to_event(&snapshot(PolledStatus::Working {
            process: ProcessIdentity::Pid(42),
            task_name: Some("真实任务".to_string()),
            elapsed: Some(Duration::from_secs(5)),
        }));
        let payload = object(&value);
        assert_eq!(
            payload.get("hasProcessPid").and_then(|v| v.as_bool()),
            Some(true),
            "真实 PID 工作快照必须显式标记 hasProcessPid=true"
        );
        assert_eq!(payload.get("pid").and_then(|v| v.as_u64()), Some(42));
        assert_eq!(
            payload.get("taskName").and_then(|v| v.as_str()),
            Some("真实任务")
        );
        assert!(
            payload
                .get("startedAtMs")
                .and_then(|v| v.as_u64())
                .is_some(),
            "真实 PID 且有运行时长时必须下发开始时间"
        );
        assert_eq!(
            payload.get("elapsedMs").and_then(|v| v.as_u64()),
            Some(5_000)
        );
    }

    #[test]
    fn resting_and_disconnected_carry_no_pid_marker() {
        for status in [
            PolledStatus::Resting,
            PolledStatus::Disconnected {
                reason: DisconnectReason::Timeout,
            },
        ] {
            let value = snapshot_to_event(&snapshot(status));
            let payload = object(&value);
            assert!(
                !payload.contains_key("hasProcessPid"),
                "resting/disconnected 不得携带工作 PID 标记"
            );
            assert!(!payload.contains_key("pid"));
        }
    }
}
