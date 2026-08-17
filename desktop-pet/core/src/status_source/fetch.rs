//! 固定 loopback 状态端点的无凭据 HTTP 读取与 fallback。

use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Instant;

use super::{
    parse_v1_status, parse_worker_status, ParsedStatus, ProcessIdentity, SourceResult, StatusError,
    MAX_RESPONSE_BYTES, REQUEST_TIMEOUT, STATUS_URL, STATUS_V1_URL,
};

/// 按固定常量发起一次只读请求：v1 统一状态优先，失败立即回退旧端点。
pub fn fetch_status() -> Result<SourceResult, StatusError> {
    fetch_first_available(&[STATUS_V1_URL, STATUS_URL])
}

pub(super) fn fetch_first_available(urls: &[&str]) -> Result<SourceResult, StatusError> {
    let mut last_error = StatusError::Unavailable;
    for url in urls {
        match fetch_status_at(url) {
            Ok(result) => return Ok(result),
            Err(error) => last_error = error,
        }
    }
    Err(last_error)
}

pub(super) fn fetch_status_at(url: &str) -> Result<SourceResult, StatusError> {
    let (host, port, path) = split_loopback_url(url).ok_or(StatusError::Invalid)?;
    let mut addresses = (host.as_str(), port)
        .to_socket_addrs()
        .map_err(|_| StatusError::Unavailable)?;
    let address = addresses.next().ok_or(StatusError::Unavailable)?;

    let started = Instant::now();
    let mut stream = TcpStream::connect_timeout(&address, REQUEST_TIMEOUT).map_err(map_io_error)?;
    stream
        .set_read_timeout(Some(REQUEST_TIMEOUT))
        .map_err(|_| StatusError::Unavailable)?;
    stream
        .set_write_timeout(Some(REQUEST_TIMEOUT))
        .map_err(|_| StatusError::Unavailable)?;

    // 无 Cookie、无 Authorization、无 Referer；User-Agent 固定且不含凭据。
    let request = format!(
        "GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\nAccept: application/json\r\nUser-Agent: deepseek-desktop-pet/0.1\r\n\r\n"
    );
    stream.write_all(request.as_bytes()).map_err(map_io_error)?;

    let mut response = Vec::with_capacity(2048);
    let mut chunk = [0u8; 2048];
    loop {
        if started.elapsed() > REQUEST_TIMEOUT {
            return Err(StatusError::Timeout);
        }
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(read) => {
                response.extend_from_slice(&chunk[..read]);
                if response.len() > MAX_RESPONSE_BYTES {
                    return Err(StatusError::Invalid);
                }
            }
            Err(error) if is_timeout(&error) => return Err(StatusError::Timeout),
            Err(error) => return Err(map_io_error(error)),
        }
    }

    let text = String::from_utf8(response).map_err(|_| StatusError::Invalid)?;
    parse_http_response(&text, path == "/api/v1/status")
}

pub(super) fn split_loopback_url(url: &str) -> Option<(String, u16, String)> {
    let rest = url.strip_prefix("http://")?;
    let (authority, path) = rest.split_once('/')?;
    if authority.contains('@') {
        return None;
    }
    if !matches!(path, "api/v1/status" | "api/worker-status") {
        // 路径固定；任何其它路径（包括 /api/balance）一律拒绝。
        return None;
    }
    let (host, port) = match authority.rsplit_once(':') {
        Some((host, port)) => (host, port.parse::<u16>().ok()?),
        None => (authority, 80),
    };
    if host != "127.0.0.1" {
        // 仅允许固定 loopback 地址，不接受任何用户输入或其它主机。
        return None;
    }
    Some((host.to_string(), port, format!("/{path}")))
}

fn parse_http_response(text: &str, is_v1: bool) -> Result<SourceResult, StatusError> {
    let (head, body) = text.split_once("\r\n\r\n").ok_or(StatusError::Invalid)?;
    let mut lines = head.split("\r\n");
    let status_line = lines.next().ok_or(StatusError::Invalid)?;
    let status_code: u16 = status_line
        .split_whitespace()
        .nth(1)
        .ok_or(StatusError::Invalid)?
        .parse()
        .map_err(|_| StatusError::Invalid)?;
    if status_code != 200 {
        return Err(StatusError::Unavailable);
    }
    for line in lines {
        let lower = line.to_ascii_lowercase();
        if let Some(value) = lower.strip_prefix("content-encoding:") {
            let encoding = value.trim();
            if !encoding.is_empty() && !encoding.eq_ignore_ascii_case("identity") {
                return Err(StatusError::Invalid);
            }
        }
    }
    if body.is_empty() {
        return Err(StatusError::Invalid);
    }
    if is_v1 {
        return parse_v1_status(body);
    }
    match parse_worker_status(body)? {
        ParsedStatus {
            is_available: false,
            ..
        } => Err(StatusError::Unavailable),
        ParsedStatus {
            active: true,
            pid: Some(pid),
            task_hint,
            ..
        } => Ok(SourceResult::Working {
            process: ProcessIdentity::Pid(pid),
            task_hint,
        }),
        ParsedStatus { active: false, .. } => Ok(SourceResult::Resting),
        _ => Err(StatusError::Invalid),
    }
}

fn map_io_error(error: std::io::Error) -> StatusError {
    if is_timeout(&error) {
        StatusError::Timeout
    } else {
        StatusError::Unavailable
    }
}

fn is_timeout(error: &std::io::Error) -> bool {
    matches!(
        error.kind(),
        std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock
    )
}
