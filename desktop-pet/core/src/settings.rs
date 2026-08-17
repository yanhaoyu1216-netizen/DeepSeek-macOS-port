//! UI 设置：解析、序列化、默认值与跨显示器位置夹取。
//!
//! 本模块只包含纯逻辑（零外部依赖），文件 I/O 由 Tauri 壳完成：
//! - 设置文件损坏时回退默认值；
//! - 位置按逻辑像素保存，恢复时处理 DPI 缩放与显示器丢失；
//! - 只保存本应用自己的 UI 设置，不触碰其它应用配置。

use crate::json::{self, JsonNumber, JsonValue};

/// 当前设置文件版本。
pub const SETTINGS_VERSION: u32 = 1;
/// 角色窗口固定逻辑尺寸。
pub const WINDOW_WIDTH: f64 = 240.0;
pub const WINDOW_HEIGHT: f64 = 240.0;
/// 默认边距：主屏右下方、任务栏上方留出 24 px。
pub const DEFAULT_MARGIN: f64 = 24.0;

#[derive(Debug, Clone, PartialEq)]
pub struct SavedPosition {
    pub x: f64,
    pub y: f64,
    pub monitor: Option<String>,
    pub scale_factor: f64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct UiSettings {
    pub version: u32,
    pub locked: bool,
    pub visible: bool,
    pub position: Option<SavedPosition>,
}

/// 逻辑像素矩形（已除以 DPI），用于夹取计算。
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct LogicalRect {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

/// 壳层上报的显示器信息（逻辑坐标）。
#[derive(Debug, Clone, PartialEq)]
pub struct MonitorInfo {
    pub name: Option<String>,
    pub logical: LogicalRect,
    pub scale_factor: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SettingsError {
    InvalidJson,
    InvalidSchema,
}

impl std::fmt::Display for SettingsError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            SettingsError::InvalidJson => write!(f, "settings file is not valid JSON"),
            SettingsError::InvalidSchema => write!(f, "settings file has an invalid schema"),
        }
    }
}

impl std::error::Error for SettingsError {}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ClampPosition {
    pub x: f64,
    pub y: f64,
    pub adjusted: bool,
}

pub fn default_settings() -> UiSettings {
    UiSettings {
        version: SETTINGS_VERSION,
        locked: false,
        visible: true,
        position: None,
    }
}

/// 主屏右下方默认位置：留出 `margin` 边距。
pub fn default_position(area: LogicalRect, margin: f64) -> (f64, f64) {
    let x = (area.x + area.width - WINDOW_WIDTH - margin).max(area.x);
    let y = (area.y + area.height - WINDOW_HEIGHT - margin).max(area.y);
    (x, y)
}

/// 把窗口夹取到可见区域内；区域小于窗口时贴住区域原点。
pub fn clamp_position(x: f64, y: f64, area: LogicalRect, margin: f64) -> ClampPosition {
    let max_x = area.x + area.width - WINDOW_WIDTH - margin;
    let max_y = area.y + area.height - WINDOW_HEIGHT - margin;
    let clamped_x = x.clamp(area.x, max_x.max(area.x));
    let clamped_y = y.clamp(area.y, max_y.max(area.y));
    ClampPosition {
        x: clamped_x,
        y: clamped_y,
        adjusted: (clamped_x - x).abs() > 0.5 || (clamped_y - y).abs() > 0.5,
    }
}

fn rect_contains(rect: LogicalRect, x: f64, y: f64) -> bool {
    x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height
}

/// 恢复位置：
/// - 无保存位置 -> 主屏右下方默认位置；
/// - 保存显示器仍存在 -> 夹取到该显示器；
/// - 保存显示器丢失但保存点仍落在某个显示器内 -> 使用该显示器；
/// - 保存点在所有显示器之外 -> 夹取到主屏（主屏缺失时用第一个显示器）。
pub fn resolve_position(
    saved: Option<&SavedPosition>,
    monitors: &[MonitorInfo],
    primary_index: usize,
    margin: f64,
) -> (f64, f64) {
    let Some(primary) = monitors.get(primary_index).or_else(|| monitors.first()) else {
        // 没有任何显示器信息时给出保守位置，壳层会再尝试主屏。
        return (margin, margin);
    };
    let Some(saved) = saved else {
        return default_position(primary.logical, margin);
    };

    let saved_monitor = monitors.iter().find(|monitor| {
        saved.monitor.as_deref().is_some_and(|name| {
            monitor
                .name
                .as_deref()
                .is_some_and(|available| available.eq_ignore_ascii_case(name))
        })
    });
    let target = saved_monitor
        .or_else(|| {
            monitors
                .iter()
                .find(|monitor| rect_contains(monitor.logical, saved.x, saved.y))
        })
        .unwrap_or(primary);
    let (position_x, position_y) = if saved_monitor.is_some() {
        // 保存的坐标是相对于保存显示器左上角的，恢复时先换算成全局坐标。
        (saved.x + target.logical.x, saved.y + target.logical.y)
    } else {
        (saved.x, saved.y)
    };
    let clamped = clamp_position(position_x, position_y, target.logical, margin);
    (clamped.x, clamped.y)
}

/// 严格解析设置文件；任何已知字段类型错误或版本不支持都视为损坏。
pub fn parse_settings(input: &str) -> Result<UiSettings, SettingsError> {
    let value = json::parse(input).map_err(|_| SettingsError::InvalidJson)?;
    let JsonValue::Object(fields) = value else {
        return Err(SettingsError::InvalidSchema);
    };

    let mut version: Option<u32> = None;
    let mut locked: Option<bool> = None;
    let mut visible: Option<bool> = None;
    let mut position: Option<SavedPosition> = None;

    for (key, value) in fields {
        match key.as_str() {
            "version" => {
                let JsonValue::Number(JsonNumber::Int(number)) = value else {
                    return Err(SettingsError::InvalidSchema);
                };
                version = Some(u32::try_from(number).map_err(|_| SettingsError::InvalidSchema)?);
            }
            "locked" => {
                let JsonValue::Bool(value) = value else {
                    return Err(SettingsError::InvalidSchema);
                };
                locked = Some(value);
            }
            "visible" => {
                let JsonValue::Bool(value) = value else {
                    return Err(SettingsError::InvalidSchema);
                };
                visible = Some(value);
            }
            "position" => {
                position = Some(parse_position(value)?);
            }
            // 未知字段忽略（前向兼容）。
            _ => {}
        }
    }

    let version = version.unwrap_or(SETTINGS_VERSION);
    if version != SETTINGS_VERSION {
        // 未知版本：不猜测旧格式，回退默认值。
        return Err(SettingsError::InvalidSchema);
    }
    Ok(UiSettings {
        version,
        locked: locked.unwrap_or(false),
        visible: visible.unwrap_or(true),
        position,
    })
}

fn parse_position(value: JsonValue) -> Result<SavedPosition, SettingsError> {
    let JsonValue::Object(fields) = value else {
        return Err(SettingsError::InvalidSchema);
    };
    let mut x: Option<f64> = None;
    let mut y: Option<f64> = None;
    let mut monitor: Option<String> = None;
    let mut scale_factor: Option<f64> = None;
    for (key, value) in fields {
        match key.as_str() {
            "x" => x = Some(parse_number(value)?),
            "y" => y = Some(parse_number(value)?),
            "monitor" => {
                let JsonValue::String(value) = value else {
                    return Err(SettingsError::InvalidSchema);
                };
                monitor = Some(value);
            }
            "scaleFactor" => {
                let scale = parse_number(value)?;
                if scale <= 0.0 {
                    return Err(SettingsError::InvalidSchema);
                }
                scale_factor = Some(scale);
            }
            _ => {}
        }
    }
    Ok(SavedPosition {
        x: x.ok_or(SettingsError::InvalidSchema)?,
        y: y.ok_or(SettingsError::InvalidSchema)?,
        monitor,
        scale_factor: scale_factor.unwrap_or(1.0),
    })
}

fn parse_number(value: JsonValue) -> Result<f64, SettingsError> {
    match value {
        JsonValue::Number(JsonNumber::Int(number)) => Ok(number as f64),
        JsonValue::Number(JsonNumber::Float(number)) => Ok(number),
        _ => Err(SettingsError::InvalidSchema),
    }
}

/// 序列化设置（供壳层原子写盘）。
pub fn serialize_settings(settings: &UiSettings) -> String {
    let mut out = String::from("{\"version\":");
    out.push_str(&settings.version.to_string());
    out.push_str(",\"locked\":");
    out.push_str(if settings.locked { "true" } else { "false" });
    out.push_str(",\"visible\":");
    out.push_str(if settings.visible { "true" } else { "false" });
    match &settings.position {
        Some(position) => {
            out.push_str(",\"position\":{\"x\":");
            out.push_str(&format_number(position.x));
            out.push_str(",\"y\":");
            out.push_str(&format_number(position.y));
            if let Some(monitor) = &position.monitor {
                out.push_str(",\"monitor\":\"");
                out.push_str(&escape_json_string(monitor));
                out.push('"');
            }
            out.push_str(",\"scaleFactor\":");
            out.push_str(&format_number(position.scale_factor));
            out.push('}');
        }
        None => {}
    }
    out.push('}');
    out
}

fn format_number(value: f64) -> String {
    let text = format!("{value}");
    if text == "-0" {
        "0".to_string()
    } else {
        text
    }
}

fn escape_json_string(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{0008}' => out.push_str("\\b"),
            '\u{000C}' => out.push_str("\\f"),
            ch if (ch as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", ch as u32));
            }
            ch => out.push(ch),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn area(x: f64, y: f64, width: f64, height: f64) -> LogicalRect {
        LogicalRect {
            x,
            y,
            width,
            height,
        }
    }

    #[test]
    fn parses_full_settings_and_round_trips() {
        let monitor = r"\\.\DISPLAY1";
        let input = format!(
            r#"{{"version":1,"locked":true,"visible":false,"position":{{"x":1200.5,"y":620,"monitor":"{escaped}","scaleFactor":1.25}},"future_field":"ignored"}}"#,
            escaped = escape_json_string(monitor)
        );
        let parsed = parse_settings(&input).expect("valid settings");
        assert!(parsed.locked);
        assert!(!parsed.visible);
        let position = parsed.position.as_ref().expect("position");
        assert_eq!(position.x, 1200.5);
        assert_eq!(position.y, 620.0);
        assert_eq!(position.monitor.as_deref(), Some(monitor));
        assert_eq!(position.scale_factor, 1.25);

        let serialized = serialize_settings(&parsed);
        assert_eq!(parse_settings(&serialized).expect("round trip"), parsed);
    }

    #[test]
    fn missing_fields_fall_back_to_defaults() {
        let parsed = parse_settings("{}").expect("empty object");
        assert_eq!(parsed, default_settings());

        let minimal = parse_settings(r#"{"version":1}"#).expect("version only");
        assert_eq!(minimal, default_settings());
    }

    #[test]
    fn corrupted_files_are_rejected() {
        assert_eq!(parse_settings("not json"), Err(SettingsError::InvalidJson));
        assert_eq!(parse_settings("[1,2]"), Err(SettingsError::InvalidSchema));
        assert_eq!(
            parse_settings(r#"{"version":2}"#),
            Err(SettingsError::InvalidSchema)
        );
        assert_eq!(
            parse_settings(r#"{"version":1,"locked":"yes"}"#),
            Err(SettingsError::InvalidSchema)
        );
        assert_eq!(
            parse_settings(r#"{"version":1,"visible":1}"#),
            Err(SettingsError::InvalidSchema)
        );
        assert_eq!(
            parse_settings(r#"{"version":1,"position":{"x":1}}"#),
            Err(SettingsError::InvalidSchema)
        );
        assert_eq!(
            parse_settings(r#"{"version":1,"position":{"x":"1","y":2}}"#),
            Err(SettingsError::InvalidSchema)
        );
        assert_eq!(
            parse_settings(r#"{"version":1,"position":{"x":1,"y":2,"scaleFactor":-1}}"#),
            Err(SettingsError::InvalidSchema)
        );
        assert_eq!(
            parse_settings(r#"{"version":1,"position":"nope"}"#),
            Err(SettingsError::InvalidSchema)
        );
    }

    #[test]
    fn default_position_is_bottom_right_with_margin() {
        let screen = LogicalRect {
            x: 0.0,
            y: 0.0,
            width: 1920.0,
            height: 1080.0,
        };
        assert_eq!(
            default_position(screen, DEFAULT_MARGIN),
            (1920.0 - 240.0 - 24.0, 1080.0 - 240.0 - 24.0)
        );
        let tiny = area(0.0, 0.0, 100.0, 100.0);
        assert_eq!(default_position(tiny, DEFAULT_MARGIN), (0.0, 0.0));
    }

    #[test]
    fn clamps_into_visible_area_and_reports_adjustment() {
        let screen = area(0.0, 0.0, 1920.0, 1080.0);
        let inside = clamp_position(100.0, 100.0, screen, DEFAULT_MARGIN);
        assert_eq!((inside.x, inside.y), (100.0, 100.0));
        assert!(!inside.adjusted);

        let left = clamp_position(-500.0, 300.0, screen, DEFAULT_MARGIN);
        assert_eq!(left.x, screen.x);
        assert!(left.adjusted);

        let bottom = clamp_position(300.0, 5000.0, screen, DEFAULT_MARGIN);
        assert_eq!(
            bottom.y,
            screen.y + screen.height - WINDOW_HEIGHT - DEFAULT_MARGIN
        );
        assert!(bottom.adjusted);

        let tiny = clamp_position(50.0, 50.0, area(10.0, 20.0, 100.0, 100.0), DEFAULT_MARGIN);
        assert_eq!((tiny.x, tiny.y), (10.0, 20.0));
        assert!(tiny.adjusted);
    }

    #[test]
    fn resolves_saved_monitor_or_falls_back_to_primary() {
        let monitors = vec![
            MonitorInfo {
                name: Some("\\\\.\\DISPLAY1".to_string()),
                logical: area(0.0, 0.0, 1920.0, 1080.0),
                scale_factor: 1.0,
            },
            MonitorInfo {
                name: Some("\\\\.\\DISPLAY2".to_string()),
                logical: area(1920.0, 0.0, 1920.0, 1080.0),
                scale_factor: 1.0,
            },
        ];

        let (x, y) = resolve_position(None, &monitors, 0, DEFAULT_MARGIN);
        assert_eq!(
            (x, y),
            default_position(monitors[0].logical, DEFAULT_MARGIN)
        );

        let saved = SavedPosition {
            x: 100.0,
            y: 100.0,
            monitor: Some("\\\\.\\DISPLAY2".to_string()),
            scale_factor: 1.0,
        };
        let (x, y) = resolve_position(Some(&saved), &monitors, 0, DEFAULT_MARGIN);
        assert_eq!((x, y), (1920.0 + 100.0, 100.0));

        let orphan = SavedPosition {
            x: 2000.0,
            y: 200.0,
            monitor: Some("\\\\.\\DISPLAY9".to_string()),
            scale_factor: 1.0,
        };
        let (x, y) = resolve_position(Some(&orphan), &monitors, 0, DEFAULT_MARGIN);
        assert_eq!((x, y), (2000.0, 200.0));

        let lost = SavedPosition {
            x: 5000.0,
            y: 5000.0,
            monitor: Some("\\\\.\\DISPLAY9".to_string()),
            scale_factor: 1.0,
        };
        let (x, y) = resolve_position(Some(&lost), &monitors, 0, DEFAULT_MARGIN);
        assert_eq!(
            (x, y),
            default_position(monitors[0].logical, DEFAULT_MARGIN)
        );

        let (x, y) = resolve_position(None, &monitors, 99, DEFAULT_MARGIN);
        assert_eq!(
            (x, y),
            default_position(monitors[0].logical, DEFAULT_MARGIN)
        );
    }

    #[test]
    fn scale_factor_accepts_integer_and_float() {
        let parsed = parse_settings(r#"{"version":1,"position":{"x":1,"y":2,"scaleFactor":1}}"#)
            .expect("integer scale");
        assert_eq!(parsed.position.unwrap().scale_factor, 1.0);
        let parsed = parse_settings(r#"{"version":1,"position":{"x":1,"y":2,"scaleFactor":1.5}}"#)
            .expect("float scale");
        assert_eq!(parsed.position.unwrap().scale_factor, 1.5);
    }
}
