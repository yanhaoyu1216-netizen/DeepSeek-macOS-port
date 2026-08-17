//! 状态源行为测试：schema、loopback 安全、HTTP fallback。

use super::fetch::{fetch_first_available, fetch_status_at, split_loopback_url};
use super::*;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::thread;
use std::time::{Duration, Instant};

fn parse_ok(body: &str) -> ParsedStatus {
    parse_worker_status(body).unwrap_or_else(|e| panic!("expected {body:?} to parse, got {e}"))
}

fn parse_err(body: &str) -> StatusError {
    parse_worker_status(body).expect_err(&format!("expected {body:?} to be invalid"))
}

#[test]
fn parses_three_legal_responses() {
    let working = parse_ok(
        r#"{"is_available":true,"active":true,"pid":12345,"task_hint":"  deepseek  推理  "}"#,
    );
    assert!(working.is_available);
    assert!(working.active);
    assert_eq!(working.pid, Some(12345));
    assert_eq!(working.task_hint.as_deref(), Some("deepseek 推理"));

    let idle = parse_ok(r#"{"is_available":true,"active":false}"#);
    assert!(idle.is_available);
    assert!(!idle.active);
    assert_eq!(idle.pid, None);
    assert_eq!(idle.task_hint, None);

    let unavailable = parse_ok(r#"{"is_available":false,"active":false}"#);
    assert!(!unavailable.is_available);
    assert!(!unavailable.active);
}

#[test]
fn rejects_wrong_types() {
    assert_eq!(
        parse_err(r#"{"is_available":1,"active":false}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":"yes"}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":null,"active":false}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":true,"pid":"123"}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":true,"pid":123.0}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":true,"pid":-1}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":true,"pid":0}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":true,"pid":4294967296}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":false,"task_hint":42}"#),
        StatusError::Invalid
    );
}

#[test]
fn rejects_missing_fields_and_bad_semantics() {
    assert_eq!(parse_err(r#"{}"#), StatusError::Invalid);
    assert_eq!(parse_err(r#"{"is_available":true}"#), StatusError::Invalid);
    assert_eq!(parse_err(r#"{"active":false}"#), StatusError::Invalid);
    assert_eq!(
        parse_err(r#"{"is_available":true,"active":true}"#),
        StatusError::Invalid
    );
    assert_eq!(
        parse_err(r#"{"is_available":false,"active":true,"pid":1}"#),
        StatusError::Invalid
    );
    assert_eq!(parse_err(r#"not json"#), StatusError::Invalid);
    assert_eq!(parse_err(r#"[1,2]"#), StatusError::Invalid);
}

#[test]
fn ignores_unknown_fields_but_not_their_types() {
    let parsed = parse_ok(
        r#"{"is_available":true,"active":true,"pid":7,"task_hint":"x","future_field":{"a":1}}"#,
    );
    assert_eq!(parsed.pid, Some(7));
}

#[test]
fn sanitizes_task_hint() {
    assert_eq!(
        sanitize_task_hint("  a\t b\n\n c  ").as_deref(),
        Some("a b c")
    );
    assert_eq!(
        sanitize_task_hint("a\u{0000}b\u{0007}c"),
        Some("abc".to_string())
    );
    assert_eq!(sanitize_task_hint("   "), None);
    assert_eq!(sanitize_task_hint(""), None);

    let long = "字".repeat(70);
    let truncated = sanitize_task_hint(&long).unwrap();
    assert_eq!(truncated.chars().count(), MAX_TASK_HINT_CHARS);
    assert!(truncated.ends_with('…'));
    assert_eq!(
        truncated.chars().filter(|c| *c == '…').count(),
        1,
        "截断必须只出现一个省略号"
    );

    let exactly = "x".repeat(60);
    assert_eq!(sanitize_task_hint(&exactly), Some(exactly));
}

#[test]
fn urls_are_fixed_loopback_only() {
    assert_eq!(STATUS_V1_URL, "http://127.0.0.1:4174/api/v1/status");
    assert_eq!(STATUS_URL, "http://127.0.0.1:4174/api/worker-status");
    assert!(!STATUS_V1_URL.contains("balance"), "URL 禁止 /api/balance");
    assert!(!STATUS_V1_URL.contains("key"), "URL 不得携带密钥字样");
    assert!(!STATUS_URL.contains("balance"), "URL 禁止 /api/balance");
    assert!(!STATUS_URL.contains("key"), "URL 不得携带密钥字样");
    assert!(split_loopback_url(STATUS_V1_URL).is_some());
    assert!(split_loopback_url(STATUS_URL).is_some());
    assert!(split_loopback_url("http://127.0.0.1:4174/api/balance").is_none());
    assert!(split_loopback_url("http://127.0.0.1:4174/api/v1/balance").is_none());
    assert!(split_loopback_url("http://localhost:4174/api/v1/status").is_none());
    assert!(split_loopback_url("http://localhost:4174/api/worker-status").is_none());
    assert!(split_loopback_url("https://127.0.0.1:4174/api/v1/status").is_none());
    assert!(split_loopback_url("http://user@127.0.0.1:4174/api/v1/status").is_none());
}

fn spawn_responder(
    listener: TcpListener,
    response_body: String,
    status_line: String,
    extra_headers: String,
    assert_request: impl FnOnce(&str) + Send + 'static,
) -> thread::JoinHandle<()> {
    let response = format!(
        "{status_line}\r\nContent-Length: {}\r\n{extra_headers}\r\n{response_body}",
        response_body.len()
    );
    thread::spawn(move || {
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
    })
}

fn serve_once(
    path: &str,
    response_body: &str,
    status_line: &str,
    extra_headers: &str,
    assert_request: impl FnOnce(&str) + Send + 'static,
) -> Result<SourceResult, StatusError> {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let server = spawn_responder(
        listener,
        response_body.to_string(),
        status_line.to_string(),
        extra_headers.to_string(),
        assert_request,
    );
    let url = format!("http://127.0.0.1:{}/{}", address.port(), path);
    let result = fetch_status_at(&url);
    server.join().unwrap();
    result
}

fn v1_working(body: &str) -> SourceResult {
    parse_v1_status(body).unwrap_or_else(|e| panic!("expected v1 {body:?} to parse, got {e}"))
}

fn v1_err(body: &str) -> StatusError {
    parse_v1_status(body).expect_err(&format!("expected v1 {body:?} to be rejected"))
}

#[test]
fn fetches_working_without_credentials_or_referer() {
    let result = serve_once(
        "api/worker-status",
        r#"{"is_available":true,"active":true,"pid":12345,"task_hint":"任务A"}"#,
        "HTTP/1.1 200 OK",
        "",
        |request| {
            let lower = request.to_ascii_lowercase();
            assert!(lower.starts_with("get /api/worker-status http/1.1"));
            assert!(!lower.contains("cookie"), "请求不得携带 Cookie");
            assert!(
                !lower.contains("authorization"),
                "请求不得携带 Authorization"
            );
            assert!(!lower.contains("referer"), "请求不得携带 Referer");
            assert!(lower.contains("host: 127.0.0.1:"));
        },
    );
    assert_eq!(
        result,
        Ok(SourceResult::Working {
            process: ProcessIdentity::Pid(12345),
            task_hint: Some("任务A".to_string()),
        })
    );
}

#[test]
fn fetches_resting_and_unavailable() {
    let resting = serve_once(
        "api/worker-status",
        r#"{"is_available":true,"active":false}"#,
        "HTTP/1.1 200 OK",
        "",
        |_| {},
    );
    assert_eq!(resting, Ok(SourceResult::Resting));

    let unavailable = serve_once(
        "api/worker-status",
        r#"{"is_available":false,"active":false}"#,
        "HTTP/1.1 200 OK",
        "",
        |_| {},
    );
    assert_eq!(unavailable, Err(StatusError::Unavailable));
}

#[test]
fn non_200_and_invalid_body_are_errors() {
    let not_found = serve_once(
        "api/worker-status",
        "not found",
        "HTTP/1.1 404 Not Found",
        "",
        |_| {},
    );
    assert_eq!(not_found, Err(StatusError::Unavailable));

    let invalid = serve_once(
        "api/worker-status",
        r#"{"is_available":true,"active":true}"#,
        "HTTP/1.1 200 OK",
        "",
        |_| {},
    );
    assert_eq!(invalid, Err(StatusError::Invalid));

    let not_json = serve_once("api/worker-status", "hello", "HTTP/1.1 200 OK", "", |_| {});
    assert_eq!(not_json, Err(StatusError::Invalid));
}

#[test]
fn connection_refused_is_unavailable() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    drop(listener);
    let url = format!("http://127.0.0.1:{port}/api/worker-status");
    assert_eq!(fetch_status_at(&url), Err(StatusError::Unavailable));
}

#[test]
fn slow_server_times_out() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let server = thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        let mut buffer = [0u8; 1024];
        // 接收请求后故意不响应
        let _ = socket.read(&mut buffer);
        thread::sleep(Duration::from_millis(1600));
    });
    let url = format!("http://127.0.0.1:{}/api/worker-status", address.port());
    let started = Instant::now();
    assert_eq!(fetch_status_at(&url), Err(StatusError::Timeout));
    assert!(started.elapsed() < Duration::from_millis(1500));
    server.join().unwrap();
}

#[test]
fn rejects_non_loopback_host_even_with_reachable_server() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    assert_eq!(
        fetch_status_at(&format!("http://localhost:{port}/api/worker-status")),
        Err(StatusError::Invalid)
    );
    drop(listener);
}

#[test]
fn v1_parses_working_with_whitelisted_hint() {
    let result = v1_working(
        r#"{
                "ok": true,
                "active_tasks": 2,
                "latest_active": {
                    "run_id": "secret-run",
                    "display_task": "  写周报  ",
                    "model": "deepseek-v4-flash",
                    "source": "desktop",
                    "api_key": "secret"
                },
                "other_active_count": 1,
                "low_balance_alerts": [{"balance": "0.01", "keychain": "secret-chain"}]
            }"#,
    );
    let SourceResult::Working { process, task_hint } = result else {
        panic!("expected working");
    };
    assert_eq!(
        process,
        ProcessIdentity::UnifiedNoPid,
        "v1 任务无 PID 时必须使用显式无 PID 标记，而非伪造 PID"
    );
    assert_eq!(process.pid(), None, "统一无 PID 身份不得暴露伪 PID");
    assert_eq!(task_hint.as_deref(), Some("写周报 另有1个 余额低"));
}

#[test]
fn v1_hint_falls_back_to_model_then_source() {
    let SourceResult::Working { task_hint, .. } = v1_working(
        r#"{"ok":true,"active_tasks":1,"latest_active":{"display_task":"","model":"  deepseek-v4  ","source":"api"}}"#,
    ) else {
        panic!("expected working");
    };
    assert_eq!(task_hint.as_deref(), Some("deepseek-v4"));

    let SourceResult::Working { task_hint, .. } = v1_working(
        r#"{"ok":true,"active_tasks":1,"latest_active":{"display_task":"","model":"","source":"desktop"}}"#,
    ) else {
        panic!("expected working");
    };
    assert_eq!(task_hint.as_deref(), Some("desktop"));
}

#[test]
fn v1_hint_without_latest_active_and_with_suffixes() {
    let SourceResult::Working { task_hint, .. } =
        v1_working(r#"{"ok":true,"active_tasks":3,"other_active_count":2}"#)
    else {
        panic!("expected working");
    };
    assert_eq!(task_hint.as_deref(), Some("另有2个"));

    let SourceResult::Working { task_hint, .. } =
        v1_working(r#"{"ok":true,"active_tasks":3,"low_balance_alerts":[{}]}"#)
    else {
        panic!("expected working");
    };
    assert_eq!(task_hint.as_deref(), Some("余额低"));

    let SourceResult::Working { task_hint, .. } = v1_working(r#"{"ok":true,"active_tasks":1}"#)
    else {
        panic!("expected working");
    };
    assert_eq!(task_hint, None);
}

#[test]
fn v1_idle_rests_even_with_other_tasks_or_alerts() {
    let result = v1_working(
        r#"{"ok":true,"active_tasks":0,"other_active_count":2,"low_balance_alerts":[{"balance":"0.01"}]}"#,
    );
    assert_eq!(result, SourceResult::Resting);
}

#[test]
fn v1_accepts_null_optional_fields() {
    let result = v1_working(
        r#"{"ok":true,"active_tasks":2,"latest_active":null,"other_active_count":null,"low_balance_alerts":null}"#,
    );
    let SourceResult::Working { task_hint, .. } = result else {
        panic!("expected working");
    };
    assert_eq!(task_hint, None);
}

#[test]
fn v1_ok_false_is_unavailable_for_fallback() {
    assert_eq!(
        parse_v1_status(r#"{"ok":false,"active_tasks":1}"#),
        Err(StatusError::Unavailable)
    );
}

#[test]
fn v1_rejects_wrong_types_and_missing_required_fields() {
    assert_eq!(v1_err(r#"{}"#), StatusError::Invalid);
    assert_eq!(v1_err(r#"{"ok":true}"#), StatusError::Invalid);
    assert_eq!(v1_err(r#"{"active_tasks":0}"#), StatusError::Invalid);
    assert_eq!(v1_err(r#"{"ok":1,"active_tasks":0}"#), StatusError::Invalid);
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":"1"}"#),
        StatusError::Invalid
    );
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":-1}"#),
        StatusError::Invalid
    );
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":1.0}"#),
        StatusError::Invalid
    );
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":1,"latest_active":[]}"#),
        StatusError::Invalid
    );
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":1,"latest_active":{"display_task":7}}"#),
        StatusError::Invalid
    );
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":1,"other_active_count":"2"}"#),
        StatusError::Invalid
    );
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":1,"other_active_count":-1}"#),
        StatusError::Invalid
    );
    assert_eq!(
        v1_err(r#"{"ok":true,"active_tasks":1,"low_balance_alerts":{}}"#),
        StatusError::Invalid
    );
    assert_eq!(v1_err(r#"[]"#), StatusError::Invalid);
}

#[test]
fn v1_never_reads_balance_amounts_or_keychain_fields() {
    let result = v1_working(
        r#"{
                "ok": true,
                "active_tasks": 1,
                "balance": {"amount": "0.01", "currency": "CNY"},
                "keychain": "super-secret",
                "latest_active": {
                    "display_task": "任务",
                    "balance": {"amount": "0.01"},
                    "keychain": "secret",
                    "api_key": "secret",
                    "run_id": "secret-run"
                },
                "low_balance_alerts": [
                    {"balance": "0.0001", "keychain": "secret-chain", "api_key": "secret"}
                ]
            }"#,
    );
    let SourceResult::Working { process, task_hint } = result else {
        panic!("expected working");
    };
    assert_eq!(process, ProcessIdentity::UnifiedNoPid);
    assert_eq!(task_hint.as_deref(), Some("任务 余额低"));
}

#[test]
fn v1_fetch_is_loopback_only_without_credentials() {
    let result = serve_once(
        "api/v1/status",
        r#"{"ok":true,"active_tasks":1,"latest_active":{"display_task":"任务A"}}"#,
        "HTTP/1.1 200 OK",
        "",
        |request| {
            let lower = request.to_ascii_lowercase();
            assert!(lower.starts_with("get /api/v1/status http/1.1"));
            assert!(!lower.contains("cookie"), "请求不得携带 Cookie");
            assert!(
                !lower.contains("authorization"),
                "请求不得携带 Authorization"
            );
            assert!(!lower.contains("referer"), "请求不得携带 Referer");
            assert!(lower.contains("host: 127.0.0.1:"));
        },
    );
    assert_eq!(
        result,
        Ok(SourceResult::Working {
            process: ProcessIdentity::UnifiedNoPid,
            task_hint: Some("任务A".to_string()),
        })
    );
}

#[test]
fn v1_failure_falls_back_to_worker_status() {
    let v1_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let old_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let v1_port = v1_listener.local_addr().unwrap().port();
    let old_port = old_listener.local_addr().unwrap().port();

    let v1_server = spawn_responder(
        v1_listener,
        "not found".to_string(),
        "HTTP/1.1 404 Not Found".to_string(),
        String::new(),
        |_| {},
    );
    let old_server = spawn_responder(
        old_listener,
        r#"{"is_available":true,"active":true,"pid":99,"task_hint":"旧任务"}"#.to_string(),
        "HTTP/1.1 200 OK".to_string(),
        String::new(),
        |request| {
            assert!(request.starts_with("GET /api/worker-status HTTP/1.1"));
        },
    );

    let result = fetch_first_available(&[
        &format!("http://127.0.0.1:{v1_port}/api/v1/status"),
        &format!("http://127.0.0.1:{old_port}/api/worker-status"),
    ]);
    v1_server.join().unwrap();
    old_server.join().unwrap();
    assert_eq!(
        result,
        Ok(SourceResult::Working {
            process: ProcessIdentity::Pid(99),
            task_hint: Some("旧任务".to_string()),
        })
    );
}

#[test]
fn v1_invalid_body_falls_back_to_worker_status() {
    let v1_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let old_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let v1_port = v1_listener.local_addr().unwrap().port();
    let old_port = old_listener.local_addr().unwrap().port();

    let v1_server = spawn_responder(
        v1_listener,
        r#"{"ok":true,"active_tasks":"x"}"#.to_string(),
        "HTTP/1.1 200 OK".to_string(),
        String::new(),
        |_| {},
    );
    let old_server = spawn_responder(
        old_listener,
        r#"{"is_available":true,"active":false}"#.to_string(),
        "HTTP/1.1 200 OK".to_string(),
        String::new(),
        |_| {},
    );

    let result = fetch_first_available(&[
        &format!("http://127.0.0.1:{v1_port}/api/v1/status"),
        &format!("http://127.0.0.1:{old_port}/api/worker-status"),
    ]);
    v1_server.join().unwrap();
    old_server.join().unwrap();
    assert_eq!(result, Ok(SourceResult::Resting));
}

#[test]
fn v1_connection_refused_falls_back_to_worker_status() {
    let v1_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let v1_port = v1_listener.local_addr().unwrap().port();
    drop(v1_listener);

    let old_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let old_port = old_listener.local_addr().unwrap().port();
    let old_server = spawn_responder(
        old_listener,
        r#"{"is_available":true,"active":true,"pid":7,"task_hint":"回退"}"#.to_string(),
        "HTTP/1.1 200 OK".to_string(),
        String::new(),
        |_| {},
    );

    let result = fetch_first_available(&[
        &format!("http://127.0.0.1:{v1_port}/api/v1/status"),
        &format!("http://127.0.0.1:{old_port}/api/worker-status"),
    ]);
    old_server.join().unwrap();
    assert_eq!(
        result,
        Ok(SourceResult::Working {
            process: ProcessIdentity::Pid(7),
            task_hint: Some("回退".to_string()),
        })
    );
}

#[test]
fn both_endpoints_fail_returns_error() {
    let v1_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let v1_port = v1_listener.local_addr().unwrap().port();
    drop(v1_listener);
    let old_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let old_port = old_listener.local_addr().unwrap().port();
    drop(old_listener);

    let result = fetch_first_available(&[
        &format!("http://127.0.0.1:{v1_port}/api/v1/status"),
        &format!("http://127.0.0.1:{old_port}/api/worker-status"),
    ]);
    assert_eq!(result, Err(StatusError::Unavailable));
}

#[test]
fn v1_success_skips_old_endpoint() {
    let v1_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let old_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    old_listener.set_nonblocking(true).unwrap();
    let v1_port = v1_listener.local_addr().unwrap().port();
    let old_port = old_listener.local_addr().unwrap().port();

    let v1_server = spawn_responder(
        v1_listener,
        r#"{"ok":true,"active_tasks":1,"latest_active":{"display_task":"新任务"}}"#.to_string(),
        "HTTP/1.1 200 OK".to_string(),
        String::new(),
        |_| {},
    );
    let result = fetch_first_available(&[
        &format!("http://127.0.0.1:{v1_port}/api/v1/status"),
        &format!("http://127.0.0.1:{old_port}/api/worker-status"),
    ]);
    v1_server.join().unwrap();

    match old_listener.accept() {
        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {}
        other => panic!("旧端点不应被访问，收到 {other:?}"),
    }
    assert_eq!(
        result,
        Ok(SourceResult::Working {
            process: ProcessIdentity::UnifiedNoPid,
            task_hint: Some("新任务".to_string()),
        })
    );
}
