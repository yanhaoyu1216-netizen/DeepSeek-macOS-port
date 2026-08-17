//! Monitor 状态响应的严格 JSON 解析。

use crate::json::{self, JsonNumber, JsonValue};

use super::{ParsedStatus, ProcessIdentity, SourceResult, StatusError, MAX_TASK_HINT_CHARS};

/// 对响应体做严格 schema 校验（不包含未知字段的类型猜测）。
pub fn parse_worker_status(body: &str) -> Result<ParsedStatus, StatusError> {
    let value = json::parse(body).map_err(|_| StatusError::Invalid)?;
    let JsonValue::Object(fields) = value else {
        return Err(StatusError::Invalid);
    };

    let mut is_available: Option<bool> = None;
    let mut active: Option<bool> = None;
    let mut pid: Option<u32> = None;
    let mut task_hint: Option<String> = None;

    for (key, value) in fields {
        match key.as_str() {
            "is_available" => {
                let JsonValue::Bool(value) = value else {
                    return Err(StatusError::Invalid);
                };
                is_available = Some(value);
            }
            "active" => {
                let JsonValue::Bool(value) = value else {
                    return Err(StatusError::Invalid);
                };
                active = Some(value);
            }
            "pid" => {
                let JsonValue::Number(JsonNumber::Int(value)) = value else {
                    return Err(StatusError::Invalid);
                };
                let value = u64::try_from(value)
                    .ok()
                    .and_then(|v| u32::try_from(v).ok())
                    .filter(|v| *v > 0)
                    .ok_or(StatusError::Invalid)?;
                pid = Some(value);
            }
            "task_hint" => {
                let JsonValue::String(value) = value else {
                    return Err(StatusError::Invalid);
                };
                task_hint = Some(value);
            }
            // 未知字段忽略（前向兼容），但绝不把未知字段用于状态判断。
            _ => {}
        }
    }

    let is_available = is_available.ok_or(StatusError::Invalid)?;
    let active = active.ok_or(StatusError::Invalid)?;
    if !is_available && active {
        // 读取失败响应不允许声称有活跃任务。
        return Err(StatusError::Invalid);
    }
    if is_available && active && pid.is_none() {
        // 工作态必须携带进程 PID，否则视为不可识别数据。
        return Err(StatusError::Invalid);
    }

    let task_hint = task_hint.as_deref().and_then(sanitize_task_hint);
    Ok(ParsedStatus {
        is_available,
        active,
        pid,
        task_hint,
    })
}

/// 严格解析 v1 统一状态响应体。
///
/// 只读取 `ok` / `active_tasks` / `latest_active`（白名单
/// `display_task` / `model` / `source`）/ `other_active_count` /
/// `low_balance_alerts`（只判空）。余额金额、Keychain、run_id、api_key 等
/// 字段一律不读取、不透出。`active_tasks > 0` 即工作态；v1 任务没有可验证
/// PID 时使用 [`ProcessIdentity::UnifiedNoPid`] 显式表示。
pub fn parse_v1_status(body: &str) -> Result<SourceResult, StatusError> {
    let value = json::parse(body).map_err(|_| StatusError::Invalid)?;
    let JsonValue::Object(fields) = value else {
        return Err(StatusError::Invalid);
    };

    let mut ok: Option<bool> = None;
    let mut active_tasks: Option<u64> = None;
    let mut latest_active: Option<JsonValue> = None;
    let mut other_active_count: Option<u64> = None;
    let mut has_low_balance_alerts = false;

    for (key, value) in fields {
        match key.as_str() {
            "ok" => {
                let JsonValue::Bool(value) = value else {
                    return Err(StatusError::Invalid);
                };
                ok = Some(value);
            }
            "active_tasks" => {
                active_tasks = Some(parse_non_negative_count(value)?);
            }
            "latest_active" => match value {
                JsonValue::Null => {}
                JsonValue::Object(_) => latest_active = Some(value),
                _ => return Err(StatusError::Invalid),
            },
            "other_active_count" => match value {
                JsonValue::Null => {}
                _ => other_active_count = Some(parse_non_negative_count(value)?),
            },
            "low_balance_alerts" => {
                match value {
                    JsonValue::Null => {}
                    JsonValue::Array(items) => {
                        // 只关心数组是否为空；元素内的余额金额/Keychain 等绝不解析。
                        has_low_balance_alerts = !items.is_empty();
                    }
                    _ => return Err(StatusError::Invalid),
                }
            }
            // 未知字段（含余额金额、Keychain、凭据）一律忽略，不参与状态判断。
            _ => {}
        }
    }

    let ok = ok.ok_or(StatusError::Invalid)?;
    let active_tasks = active_tasks.ok_or(StatusError::Invalid)?;
    if !ok {
        // 统一状态源明确报告不可用：交由上层立即回退旧端点。
        return Err(StatusError::Unavailable);
    }
    if active_tasks == 0 {
        return Ok(SourceResult::Resting);
    }

    let mut hint = v1_latest_hint(&latest_active)?;
    if other_active_count.unwrap_or(0) > 0 {
        let suffix = format!("另有{}个", other_active_count.unwrap_or(0));
        hint = Some(match hint {
            Some(existing) => format!("{existing} {suffix}"),
            None => suffix,
        });
    }
    if has_low_balance_alerts {
        hint = Some(match hint {
            Some(existing) => format!("{existing} 余额低"),
            None => "余额低".to_string(),
        });
    }
    let task_hint = hint.and_then(|hint| sanitize_task_hint(&hint));
    Ok(SourceResult::Working {
        process: ProcessIdentity::UnifiedNoPid,
        task_hint,
    })
}

/// `latest_active` 白名单字段，按此顺序取第一个非空值生成任务提示。
const V1_TASK_HINT_FIELDS: [&str; 3] = ["display_task", "model", "source"];

fn v1_latest_hint(latest_active: &Option<JsonValue>) -> Result<Option<String>, StatusError> {
    let Some(JsonValue::Object(fields)) = latest_active else {
        return Ok(None);
    };
    for key in V1_TASK_HINT_FIELDS {
        let Some((_, value)) = fields.iter().find(|(existing, _)| existing == key) else {
            continue;
        };
        let JsonValue::String(text) = value else {
            return Err(StatusError::Invalid);
        };
        if let Some(cleaned) = sanitize_task_hint(text) {
            return Ok(Some(cleaned));
        }
    }
    Ok(None)
}

fn parse_non_negative_count(value: JsonValue) -> Result<u64, StatusError> {
    let JsonValue::Number(JsonNumber::Int(value)) = value else {
        return Err(StatusError::Invalid);
    };
    u64::try_from(value).map_err(|_| StatusError::Invalid)
}

/// 归一化空白、移除控制字符、截断到 60 字符（含省略号）。
pub fn sanitize_task_hint(raw: &str) -> Option<String> {
    let mut cleaned = String::with_capacity(raw.len());
    let mut previous_was_space = false;
    for ch in raw.chars() {
        if ch.is_control() {
            continue;
        }
        if ch.is_whitespace() {
            if !cleaned.is_empty() && !previous_was_space {
                cleaned.push(' ');
            }
            previous_was_space = true;
        } else {
            cleaned.push(ch);
            previous_was_space = false;
        }
    }
    let trimmed = cleaned.trim_end();
    if trimmed.is_empty() {
        return None;
    }
    let chars: Vec<char> = trimmed.chars().collect();
    let mut out: String = chars.iter().take(MAX_TASK_HINT_CHARS).collect();
    if chars.len() > MAX_TASK_HINT_CHARS {
        out.pop();
        out.push('…');
    }
    Some(out)
}
