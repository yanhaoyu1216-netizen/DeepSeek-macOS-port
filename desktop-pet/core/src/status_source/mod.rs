//! 只读状态源：固定 loopback 地址 + 严格 schema + 无凭据请求。
//!
//! v1 统一状态端点优先；任一失败（不可用/非 200/非法）时立即回退到旧
//! `/api/worker-status`。v1 任务可能没有可验证 PID，用
//! [`ProcessIdentity::UnifiedNoPid`] 显式表示，绝不伪造 PID。

mod fetch;
mod parse;

#[cfg(test)]
mod tests;

use std::fmt;
use std::time::Duration;

pub use fetch::fetch_status;
pub use parse::{parse_v1_status, parse_worker_status, sanitize_task_hint};

/// 唯一允许读取的 v1 统一状态地址与路径（优先）。固定常量，不接受用户输入 URL。
pub const STATUS_V1_URL: &str = "http://127.0.0.1:4174/api/v1/status";
/// 唯一允许读取的旧 worker 状态地址与路径（严格 fallback）。固定常量，不接受用户输入 URL。
pub const STATUS_URL: &str = "http://127.0.0.1:4174/api/worker-status";
/// 轮询间隔。
pub const POLL_INTERVAL: Duration = Duration::from_secs(2);
/// 连接与总请求超时。
pub const REQUEST_TIMEOUT: Duration = Duration::from_secs(1);
/// 响应体上限，超过视为不可识别数据。
pub const MAX_RESPONSE_BYTES: usize = 8192;
/// 任务名最多保留字符数（含截断省略号）。
pub const MAX_TASK_HINT_CHARS: usize = 60;

/// 严格解析后的原始状态。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedStatus {
    pub is_available: bool,
    pub active: bool,
    pub pid: Option<u32>,
    pub task_hint: Option<String>,
}

/// 工作态进程身份。
///
/// 真实进程路径携带正整数 PID；v1 统一任务可能没有可验证 PID，此时使用
/// [`ProcessIdentity::UnifiedNoPid`] 显式表示。跨层（Rust 事件 -> 前端）
/// 只允许白名单标记 `hasProcessPid` 表达这一区别，禁止把 0 当 PID 下发。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProcessIdentity {
    /// v1 统一状态源明确报告 `active_tasks > 0` 但任务没有可验证 PID。
    UnifiedNoPid,
    /// 真实进程 PID，解析层已严格校验为正整数。
    Pid(u32),
}

impl ProcessIdentity {
    /// 返回真实 PID；统一无 PID 工作态返回 `None`（不暴露伪 PID）。
    pub fn pid(self) -> Option<u32> {
        match self {
            ProcessIdentity::UnifiedNoPid => None,
            ProcessIdentity::Pid(pid) => Some(pid),
        }
    }
}

/// 可用于状态机的数据源结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SourceResult {
    Working {
        process: ProcessIdentity,
        task_hint: Option<String>,
    },
    Resting,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StatusError {
    /// 连接或读取超时。
    Timeout,
    /// Monitor 未监听、非 200 响应或 is_available=false。
    Unavailable,
    /// JSON 非法、字段类型错误或语义不合法。
    Invalid,
}

impl fmt::Display for StatusError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            StatusError::Timeout => write!(f, "status request timed out"),
            StatusError::Unavailable => write!(f, "status source unavailable"),
            StatusError::Invalid => write!(f, "status payload invalid"),
        }
    }
}

impl std::error::Error for StatusError {}
