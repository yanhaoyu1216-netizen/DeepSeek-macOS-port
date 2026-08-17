//! 仅在角色双击时读取 Monitor 页面在线状态；不携带凭据，也不读取其它接口。

use std::io::{Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream};
use std::time::{Duration, Instant};

const REQUEST_TIMEOUT: Duration = Duration::from_secs(1);
const MAX_RESPONSE_BYTES: usize = 4096;

/// 读取当前是否至少有一个 Monitor 浏览器页面在线。
///
/// 连接/解析失败时交给调用方按“可尝试打开”处理，避免把 Monitor 不可用
/// 误报为页面仍在打开。此模块没有后台线程，只由双击触发。
pub fn is_open() -> Result<bool, ()> {
    let address = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 4174);
    let started = Instant::now();
    let mut stream = TcpStream::connect_timeout(&address, REQUEST_TIMEOUT).map_err(|_| ())?;
    stream
        .set_read_timeout(Some(REQUEST_TIMEOUT))
        .map_err(|_| ())?;
    stream
        .set_write_timeout(Some(REQUEST_TIMEOUT))
        .map_err(|_| ())?;
    stream
        .write_all(
            b"GET /api/monitor-presence HTTP/1.1\r\nHost: 127.0.0.1:4174\r\nConnection: close\r\nAccept: application/json\r\nUser-Agent: deepseek-desktop-pet/0.1\r\n\r\n",
        )
        .map_err(|_| ())?;

    let mut response = Vec::with_capacity(512);
    let mut buffer = [0u8; 1024];
    loop {
        if started.elapsed() > REQUEST_TIMEOUT {
            return Err(());
        }
        match stream.read(&mut buffer) {
            Ok(0) => break,
            Ok(read) => {
                response.extend_from_slice(&buffer[..read]);
                if response.len() > MAX_RESPONSE_BYTES {
                    return Err(());
                }
            }
            Err(_) => return Err(()),
        }
    }
    let response = std::str::from_utf8(&response).map_err(|_| ())?;
    parse_presence_response(response)
}

fn parse_presence_response(response: &str) -> Result<bool, ()> {
    let (head, body) = response.split_once("\r\n\r\n").ok_or(())?;
    let status = head
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .ok_or(())?;
    if status != "200" {
        return Err(());
    }
    serde_json::from_str::<serde_json::Value>(body)
        .ok()
        .and_then(|value| value.get("open").and_then(serde_json::Value::as_bool))
        .ok_or(())
}

#[cfg(test)]
mod tests {
    use super::parse_presence_response;

    #[test]
    fn accepts_only_a_boolean_open_field_from_http_200() {
        assert_eq!(
            parse_presence_response("HTTP/1.1 200 OK\r\nContent-Length: 14\r\n\r\n{\"open\":true}"),
            Ok(true)
        );
        assert_eq!(
            parse_presence_response("HTTP/1.1 200 OK\r\n\r\n{\"open\":false}"),
            Ok(false)
        );
        assert!(parse_presence_response("HTTP/1.1 404 Not Found\r\n\r\n{}").is_err());
        assert!(parse_presence_response("HTTP/1.1 200 OK\r\n\r\n{}").is_err());
    }
}
