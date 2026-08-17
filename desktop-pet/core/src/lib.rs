//! DeepSeek 桌面小助手核心（零外部依赖，便于离线构建与测试）。
//!
//! 只读取本机固定 loopback 地址的 v1 统一状态（失败回退 Worker 状态），
//! 绝不接触余额接口或凭据。

pub mod json;
pub mod poller;
pub mod process_time;
pub mod settings;
pub mod status_source;
pub mod task_slots;

pub use poller::{poll_once, DisconnectReason, PolledStatus, StatusPoller, WorkerSnapshot};
pub use process_time::ProcessTime;
pub use settings::{
    clamp_position, default_position, default_settings, parse_settings, resolve_position,
    serialize_settings, ClampPosition, LogicalRect, MonitorInfo, SavedPosition, SettingsError,
    UiSettings, DEFAULT_MARGIN,
};
pub use status_source::{
    fetch_status, parse_v1_status, parse_worker_status, ParsedStatus, ProcessIdentity,
    SourceResult, StatusError, STATUS_URL, STATUS_V1_URL,
};
pub use task_slots::{fetch_task_slots, parse_task_slots, TaskSlotRaw, TaskSlotsError};
