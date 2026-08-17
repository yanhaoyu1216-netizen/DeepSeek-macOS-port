//! 并行任务计时数据源：只读本机固定 loopback 地址的 `/api/tasks`。
//!
//! 与 `status_source` 相同的安全边界：固定 URL、无 Cookie / Authorization / Referer，
//! 严格 schema 校验，且只把计时所需的字段透出——绝不含 run_id、任务名、
//! thread 标题、模型、费用、密钥等敏感文本。

use crate::json::{self, JsonNumber, JsonValue};
use std::fmt;
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::{Duration, Instant};

/// 唯一允许读取的地址与路径。固定常量，不接受用户输入 URL。
pub const TASKS_URL: &str = "http://127.0.0.1:4174/api/tasks";

/// 单次请求超时。
pub const REQUEST_TIMEOUT: Duration = Duration::from_secs(1);

/// 响应体上限；`current` 中可能包含较长的 thread 字段，但本模块只透出计时字段。
pub const MAX_RESPONSE_BYTES: usize = 128 * 1024;

/// `started_at` 仅作为 ISO 时间串透出给前端计算，长度与字符先做形状校验。
const MAX_STARTED_AT_CHARS: usize = 64;

/// 经过严格类型校验、字段裁剪后的单槽数据。
/// 只包含计时所需字段；敏感字段在解析时直接丢弃。
#[derive(Debug, Clone, PartialEq)]
pub struct TaskSlotRaw {
    pub status: String,
    pub started_at: Option<String>,
    pub elapsed_seconds: Option<f64>,
    pub slot_released: Option<bool>,
    pub slot_note: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TaskSlotsError {
    /// 连接或读取超时。
    Timeout,
    /// Monitor 未监听、非 200 响应或 `ok` 非真。
    Unavailable,
    /// JSON 非法、字段类型错误或语义不符合 schema。
    Invalid,
}

impl fmt::Display for TaskSlotsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            TaskSlotsError::Timeout => write!(f, "task slots request timed out"),
            TaskSlotsError::Unavailable => write!(f, "task slots source unavailable"),
            TaskSlotsError::Invalid => write!(f, "task slots payload invalid"),
        }
    }
}

impl std::error::Error for TaskSlotsError {}

/// 严格解析 `/api/tasks` 响应体，只保留计时所需字段。
/// 类型错误视为整个响应不可信；非 `running` 状态由前端语义过滤，这里不越权丢弃。
pub fn parse_task_slots(body: &str) -> Result<Vec<TaskSlotRaw>, TaskSlotsError> {
    let value = json::parse(body).map_err(|_| TaskSlotsError::Invalid)?;
    let JsonValue::Object(fields) = value else {
        return Err(TaskSlotsError::Invalid);
    };

    let mut ok: Option<bool> = None;
    let mut current: Option<Vec<JsonValue>> = None;
    for (key, value) in fields {
        match key.as_str() {
            "ok" => {
                let JsonValue::Bool(value) = value else {
                    return Err(TaskSlotsError::Invalid);
                };
                ok = Some(value);
            }
            "current" => {
                let JsonValue::Array(items) = value else {
                    return Err(TaskSlotsError::Invalid);
                };
                current = Some(items);
            }
            // 未知字段忽略，但绝不用未知字段参与状态判断。
            _ => {}
        }
    }

    if ok != Some(true) {
        return Err(TaskSlotsError::Invalid);
    }
    let current = current.ok_or(TaskSlotsError::Invalid)?;

    let mut slots = Vec::with_capacity(current.len());
    for item in current {
        let JsonValue::Object(item_fields) = item else {
            return Err(TaskSlotsError::Invalid);
        };
        let mut status: Option<String> = None;
        let mut started_at: Option<String> = None;
        let mut elapsed_seconds: Option<f64> = None;
        let mut slot_released: Option<bool> = None;
        let mut slot_note: Option<String> = None;

        for (key, value) in item_fields {
            match key.as_str() {
                "status" => {
                    let JsonValue::String(value) = value else {
                        return Err(TaskSlotsError::Invalid);
                    };
                    status = Some(value);
                }
                "started_at" => match value {
                    JsonValue::Null => {}
                    JsonValue::String(value) => started_at = Some(value),
                    _ => return Err(TaskSlotsError::Invalid),
                },
                "elapsed_seconds" => match value {
                    JsonValue::Null => {}
                    _ => elapsed_seconds = Some(parse_non_negative_seconds(value)?),
                },
                "slot_released" => match value {
                    JsonValue::Null => {}
                    JsonValue::Bool(value) => slot_released = Some(value),
                    _ => return Err(TaskSlotsError::Invalid),
                },
                "slot_note" => match value {
                    JsonValue::Null => {}
                    JsonValue::String(value) => slot_note = Some(value),
                    _ => return Err(TaskSlotsError::Invalid),
                },
                // run_id / display / thread_title / model / cost_* / key 等
                // 一律不读取，从源头保证不会透出。
                _ => {}
            }
        }

        let status = status.ok_or(TaskSlotsError::Invalid)?;
        slots.push(TaskSlotRaw {
            status,
            started_at: started_at.and_then(sanitize_started_at),
            elapsed_seconds,
            slot_released,
            slot_note,
        });
    }
    Ok(slots)
}

fn parse_non_negative_seconds(value: JsonValue) -> Result<f64, TaskSlotsError> {
    match value {
        JsonValue::Number(JsonNumber::Int(value)) if value >= 0 => {
            let seconds = value as f64;
            if seconds.is_finite() {
                Ok(seconds)
            } else {
                Err(TaskSlotsError::Invalid)
            }
        }
        JsonValue::Number(JsonNumber::Float(value)) if value.is_finite() && value >= 0.0 => {
            Ok(value)
        }
        _ => Err(TaskSlotsError::Invalid),
    }
}

/// 形状校验：非空、长度受限、无控制字符。完整时间语义由前端 `Date.parse` 校验。
fn sanitize_started_at(raw: String) -> Option<String> {
    if raw.is_empty() || raw.chars().count() > MAX_STARTED_AT_CHARS {
        return None;
    }
    if raw.chars().any(char::is_control) {
        return None;
    }
    Some(raw)
}

/// 按固定常量发起一次只读请求。
pub fn fetch_task_slots() -> Result<Vec<TaskSlotRaw>, TaskSlotsError> {
    fetch_task_slots_at(TASKS_URL)
}

fn fetch_task_slots_at(url: &str) -> Result<Vec<TaskSlotRaw>, TaskSlotsError> {
    let (host, port, path) = split_loopback_url(url).ok_or(TaskSlotsError::Invalid)?;
    let mut addresses = (host.as_str(), port)
        .to_socket_addrs()
        .map_err(|_| TaskSlotsError::Unavailable)?;
    let address = addresses.next().ok_or(TaskSlotsError::Unavailable)?;

    let started = Instant::now();
    let mut stream = TcpStream::connect_timeout(&address, REQUEST_TIMEOUT).map_err(map_io_error)?;
    stream
        .set_read_timeout(Some(REQUEST_TIMEOUT))
        .map_err(|_| TaskSlotsError::Unavailable)?;
    stream
        .set_write_timeout(Some(REQUEST_TIMEOUT))
        .map_err(|_| TaskSlotsError::Unavailable)?;

    // 无 Cookie、无 Authorization、无 Referer；User-Agent 固定且不含凭据。
    let request = format!(
        "GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\nAccept: application/json\r\nUser-Agent: deepseek-desktop-pet/0.1\r\n\r\n"
    );
    stream.write_all(request.as_bytes()).map_err(map_io_error)?;

    let mut response = Vec::with_capacity(8192);
    let mut chunk = [0u8; 8192];
    loop {
        if started.elapsed() > REQUEST_TIMEOUT {
            return Err(TaskSlotsError::Timeout);
        }
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => {
                response.extend_from_slice(&chunk[..read]);
                if response.len() > MAX_RESPONSE_BYTES {
                    return Err(TaskSlotsError::Invalid);
                }
            }
            Err(error) if is_timeout(&error) => return Err(TaskSlotsError::Timeout),
            Err(error) => return Err(map_io_error(error)),
        }
    }

    let text = String::from_utf8(response).map_err(|_| TaskSlotsError::Invalid)?;
    parse_http_response(&text)
}

fn split_loopback_url(url: &str) -> Option<(String, u16, String)> {
    let rest = url.strip_prefix("http://")?;
    let (authority, path) = rest.split_once('/')?;
    if authority.contains('@') {
        return None;
    }
    if path != "api/tasks" {
        // 路径固定；任何其它路径（包括 /api/balance）一律拒绝。
        return None;
    }
    let (host, port) = match authority.rsplit_once(':') {
        Some((host, port)) => (host, port.parse::<u16>().ok()?),
        None => (authority, 80),
    };
    if host != "127.0.0.1" {
        // 仅允许固定 loopback 地址，不接受任何其它主机。
        return None;
    }
    Some((host.to_string(), port, format!("/{path}")))
}

fn parse_http_response(text: &str) -> Result<Vec<TaskSlotRaw>, TaskSlotsError> {
    let (head, body) = text.split_once("\r\n\r\n").ok_or(TaskSlotsError::Invalid)?;
    let mut lines = head.split("\r\n");
    let status_line = lines.next().ok_or(TaskSlotsError::Invalid)?;
    let status_code: u16 = status_line
        .split_whitespace()
        .nth(1)
        .ok_or(TaskSlotsError::Invalid)?
        .parse()
        .map_err(|_| TaskSlotsError::Invalid)?;
    if status_code != 200 {
        return Err(TaskSlotsError::Unavailable);
    }
    for line in lines {
        let lower = line.to_ascii_lowercase();
        if let Some(value) = lower.strip_prefix("content-encoding:") {
            let encoding = value.trim();
            if !encoding.is_empty() && !encoding.eq_ignore_ascii_case("identity") {
                return Err(TaskSlotsError::Invalid);
            }
        }
    }
    if body.is_empty() {
        return Err(TaskSlotsError::Invalid);
    }
    parse_task_slots(body)
}

fn map_io_error(error: std::io::Error) -> TaskSlotsError {
    if is_timeout(&error) {
        TaskSlotsError::Timeout
    } else {
        TaskSlotsError::Unavailable
    }
}

fn is_timeout(error: &std::io::Error) -> bool {
    matches!(
        error.kind(),
        std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    fn parse_ok(body: &str) -> Vec<TaskSlotRaw> {
        parse_task_slots(body).unwrap_or_else(|e| panic!("expected {body:?} to parse, got {e}"))
    }

    fn parse_err(body: &str) -> TaskSlotsError {
        parse_task_slots(body).expect_err(&format!("expected {body:?} to be invalid"))
    }

    fn running_sample() -> &'static str {
        r#"{
            "ok": true,
            "generated_at": "2026-08-07T00:00:00+00:00",
            "max_slots": 3,
            "current": [
                {
                    "run_id": "secret-run-id",
                    "status": "running",
                    "display": "任务名不得透出",
                    "thread_title": "thread 标题不得透出",
                    "model": "deepseek-v4-flash",
                    "cost_status": "waiting_group",
                    "api_key": "secret-key",
                    "started_at": "2026-08-07T04:52:20.526165+00:00",
                    "elapsed_seconds": 127.7,
                    "slot_released": false,
                    "slot_note": null
                },
                {
                    "run_id": "another-run-id",
                    "status": "running",
                    "started_at": "2026-08-07T04:30:41+00:00",
                    "elapsed_seconds": 1426.9,
                    "slot_released": true,
                    "slot_note": "process_gone"
                },
                {
                    "status": "queued",
                    "started_at": null,
                    "elapsed_seconds": 0,
                    "slot_released": false,
                    "slot_note": null
                }
            ],
            "history": []
        }"#
    }

    #[test]
    fn parses_and_sanitizes_known_timing_fields_only() {
        let slots = parse_ok(running_sample());
        assert_eq!(slots.len(), 3);

        assert_eq!(slots[0].status, "running");
        assert_eq!(
            slots[0].started_at.as_deref(),
            Some("2026-08-07T04:52:20.526165+00:00")
        );
        assert_eq!(slots[0].elapsed_seconds, Some(127.7));
        assert_eq!(slots[0].slot_released, Some(false));
        assert_eq!(slots[0].slot_note, None);

        // process_gone 记录保留给前端语义过滤（status 仍为 running）。
        assert_eq!(slots[1].status, "running");
        assert_eq!(slots[1].slot_released, Some(true));
        assert_eq!(slots[1].slot_note.as_deref(), Some("process_gone"));

        assert_eq!(slots[2].status, "queued");
    }

    #[test]
    fn parses_integer_elapsed_and_missing_optional_fields() {
        let slots = parse_ok(
            r#"{
                "ok": true,
                "current": [
                    {"status": "running", "elapsed_seconds": 3}
                ]
            }"#,
        );
        assert_eq!(slots.len(), 1);
        assert_eq!(slots[0].elapsed_seconds, Some(3.0));
        assert_eq!(slots[0].started_at, None);
        assert_eq!(slots[0].slot_released, None);
        assert_eq!(slots[0].slot_note, None);
    }

    #[test]
    fn accepts_null_for_optional_fields_but_not_status() {
        let slots = parse_ok(
            r#"{
                "ok": true,
                "current": [
                    {
                        "status": "running",
                        "started_at": null,
                        "elapsed_seconds": null,
                        "slot_released": null,
                        "slot_note": null
                    }
                ]
            }"#,
        );
        assert_eq!(slots[0].started_at, None);
        assert_eq!(slots[0].elapsed_seconds, None);
        assert_eq!(slots[0].slot_released, None);
        assert_eq!(slots[0].slot_note, None);

        assert_eq!(
            parse_err(r#"{"ok":true,"current":[{"status":null}]}"#),
            TaskSlotsError::Invalid
        );
    }

    #[test]
    fn sanitizes_invalid_started_at_shapes() {
        let slots = parse_ok(
            r#"{
                "ok": true,
                "current": [
                    {"status": "running", "started_at": ""},
                    {"status": "running", "started_at": "a\u0000b"},
                    {"status": "running", "started_at": "x"},
                    {"status": "running", "elapsed_seconds": 1}
                ]
            }"#,
        );
        assert_eq!(slots[0].started_at, None);
        assert_eq!(slots[1].started_at, None);
        assert_eq!(slots[2].started_at.as_deref(), Some("x"));
        assert_eq!(slots[3].started_at, None);
    }

    #[test]
    fn rejects_wrong_types_and_bad_semantics() {
        assert_eq!(
            parse_err(r#"{"ok":"true","current":[]}"#),
            TaskSlotsError::Invalid
        );
        assert_eq!(
            parse_err(r#"{"ok":true,"current":{}}"#),
            TaskSlotsError::Invalid
        );
        assert_eq!(parse_err(r#"{"current":[]}"#), TaskSlotsError::Invalid);
        assert_eq!(
            parse_err(r#"{"ok":false,"current":[]}"#),
            TaskSlotsError::Invalid
        );
        assert_eq!(parse_err(r#"not json"#), TaskSlotsError::Invalid);
        assert_eq!(parse_err(r#"[1,2]"#), TaskSlotsError::Invalid);
        assert_eq!(
            parse_err(r#"{"ok":true,"current":[1]}"#),
            TaskSlotsError::Invalid
        );
        assert_eq!(
            parse_err(r#"{"ok":true,"current":[{"status":1}]}"#),
            TaskSlotsError::Invalid
        );
        assert_eq!(
            parse_err(r#"{"ok":true,"current":[{"status":"running","elapsed_seconds":"3"}]}"#),
            TaskSlotsError::Invalid
        );
        assert_eq!(
            parse_err(r#"{"ok":true,"current":[{"status":"running","elapsed_seconds":-1}]}"#),
            TaskSlotsError::Invalid
        );
        assert_eq!(
            parse_err(r#"{"ok":true,"current":[{"status":"running","slot_released":"yes"}]}"#),
            TaskSlotsError::Invalid
        );
    }

    #[test]
    fn url_is_fixed_loopback_tasks_only() {
        assert_eq!(TASKS_URL, "http://127.0.0.1:4174/api/tasks");
        assert!(!TASKS_URL.contains("balance"), "禁止 /api/balance");
        assert!(!TASKS_URL.contains("key"), "URL 不得携带密钥字样");
        assert!(split_loopback_url(TASKS_URL).is_some());
        assert!(split_loopback_url("http://localhost:4174/api/tasks").is_none());
        assert!(split_loopback_url("http://127.0.0.1:4174/api/balance").is_none());
        assert!(split_loopback_url("http://127.0.0.1:4174/api/worker-status").is_none());
        assert!(split_loopback_url("https://127.0.0.1:4174/api/tasks").is_none());
        assert!(split_loopback_url("http://user@127.0.0.1:4174/api/tasks").is_none());
    }

    fn serve_once(
        response_body: &str,
        status_line: &str,
        assert_request: impl FnOnce(&str) + Send + 'static,
    ) -> Result<Vec<TaskSlotRaw>, TaskSlotsError> {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let response = format!(
            "{status_line}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{response_body}",
            response_body.len()
        );
        let server = thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            socket
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let mut request = Vec::new();
            let mut buffer = [0u8; 1024];
            loop {
                match socket.read(&mut buffer) {
                    Ok(0) => break,
                    Ok(read) => {
                        request.extend_from_slice(&buffer[..read]);
                        if request.windows(4).any(|window| window == b"\r\n\r\n") {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
            assert_request(&String::from_utf8_lossy(&request));
            let _ = socket.write_all(response.as_bytes());
            let _ = socket.flush();
        });
        let url = format!("http://127.0.0.1:{}/api/tasks", address.port());
        let result = fetch_task_slots_at(&url);
        server.join().unwrap();
        result
    }

    #[test]
    fn fetches_slots_without_credentials_or_referer() {
        let result = serve_once(
            r#"{"ok":true,"current":[{"status":"running","elapsed_seconds":3}]}"#,
            "HTTP/1.1 200 OK",
            |request| {
                let lower = request.to_ascii_lowercase();
                assert!(lower.starts_with("get /api/tasks http/1.1"));
                assert!(!lower.contains("cookie"), "请求不得携带 Cookie");
                assert!(
                    !lower.contains("authorization"),
                    "请求不得携带 Authorization"
                );
                assert!(!lower.contains("referer"), "请求不得携带 Referer");
                assert!(lower.contains("host: 127.0.0.1:"));
            },
        );
        assert_eq!(result.unwrap()[0].status, "running");
    }

    #[test]
    fn non_200_and_invalid_body_are_errors() {
        let not_found = serve_once("not found", "HTTP/1.1 404 Not Found", |_| {});
        assert_eq!(not_found, Err(TaskSlotsError::Unavailable));

        let bad_json = serve_once("hello", "HTTP/1.1 200 OK", |_| {});
        assert_eq!(bad_json, Err(TaskSlotsError::Invalid));
    }
}
