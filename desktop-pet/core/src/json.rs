//! 极简严格 JSON 解析器。
//!
//! 只解析 worker-status 所需的 JSON 子集（对象、数组、字符串、数字、布尔、null），
//! 完整处理转义与 Unicode 代理对，重复键、尾随数据、非法数字一律报错。

use std::fmt;

#[derive(Debug, Clone, PartialEq)]
pub enum JsonNumber {
    Int(i128),
    Float(f64),
}

impl JsonNumber {
    /// 仅当数字是合法正整数（int）时返回 u64；浮点一律拒绝。
    pub fn as_u64(&self) -> Option<u64> {
        match self {
            JsonNumber::Int(v) if *v >= 0 => u64::try_from(*v).ok(),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum JsonValue {
    Null,
    Bool(bool),
    Number(JsonNumber),
    String(String),
    Array(Vec<JsonValue>),
    Object(Vec<(String, JsonValue)>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum JsonError {
    UnexpectedEnd,
    UnexpectedChar { pos: usize, ch: char },
    InvalidEscape { pos: usize },
    InvalidUnicodeEscape { pos: usize },
    LoneSurrogate { pos: usize },
    DuplicateKey { key: String },
    NumberOverflow { pos: usize },
    TrailingData { pos: usize },
}

impl fmt::Display for JsonError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            JsonError::UnexpectedEnd => write!(f, "unexpected end of JSON input"),
            JsonError::UnexpectedChar { pos, ch } => {
                write!(f, "unexpected character {ch:?} at byte {pos}")
            }
            JsonError::InvalidEscape { pos } => write!(f, "invalid escape at byte {pos}"),
            JsonError::InvalidUnicodeEscape { pos } => {
                write!(f, "invalid unicode escape at byte {pos}")
            }
            JsonError::LoneSurrogate { pos } => write!(f, "lone surrogate at byte {pos}"),
            JsonError::DuplicateKey { key } => write!(f, "duplicate key {key:?}"),
            JsonError::NumberOverflow { pos } => write!(f, "number out of range at byte {pos}"),
            JsonError::TrailingData { pos } => write!(f, "trailing data at byte {pos}"),
        }
    }
}

impl std::error::Error for JsonError {}

pub fn parse(input: &str) -> Result<JsonValue, JsonError> {
    let mut parser = Parser {
        bytes: input.as_bytes(),
        input,
        pos: 0,
    };
    let value = parser.parse_value()?;
    parser.skip_ws();
    if parser.pos != input.len() {
        return Err(JsonError::TrailingData { pos: parser.pos });
    }
    Ok(value)
}

struct Parser<'a> {
    bytes: &'a [u8],
    input: &'a str,
    pos: usize,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn peek_digit(&self) -> bool {
        matches!(self.peek(), Some(b'0'..=b'9'))
    }

    fn consume(&mut self, byte: u8) -> bool {
        if self.peek() == Some(byte) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    fn expect(&mut self, byte: u8) -> Result<(), JsonError> {
        if self.consume(byte) {
            Ok(())
        } else {
            Err(self.unexpected())
        }
    }

    fn unexpected(&self) -> JsonError {
        match self.peek() {
            Some(b) => JsonError::UnexpectedChar {
                pos: self.pos,
                ch: b as char,
            },
            None => JsonError::UnexpectedEnd,
        }
    }

    fn skip_ws(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.pos += 1;
        }
    }

    fn parse_value(&mut self) -> Result<JsonValue, JsonError> {
        self.skip_ws();
        match self.peek() {
            None => Err(JsonError::UnexpectedEnd),
            Some(b'{') => self.parse_object(),
            Some(b'[') => self.parse_array(),
            Some(b'"') => Ok(JsonValue::String(self.parse_string()?)),
            Some(b't') => self.parse_literal("true", JsonValue::Bool(true)),
            Some(b'f') => self.parse_literal("false", JsonValue::Bool(false)),
            Some(b'n') => self.parse_literal("null", JsonValue::Null),
            Some(b'-' | b'0'..=b'9') => self.parse_number(),
            Some(b) => Err(JsonError::UnexpectedChar {
                pos: self.pos,
                ch: b as char,
            }),
        }
    }

    fn parse_literal(&mut self, literal: &str, value: JsonValue) -> Result<JsonValue, JsonError> {
        if self.input[self.pos..].starts_with(literal) {
            self.pos += literal.len();
            Ok(value)
        } else {
            Err(self.unexpected())
        }
    }

    fn parse_object(&mut self) -> Result<JsonValue, JsonError> {
        self.pos += 1; // '{'
        self.skip_ws();
        if self.consume(b'}') {
            return Ok(JsonValue::Object(Vec::new()));
        }
        let mut fields = Vec::new();
        loop {
            self.skip_ws();
            if self.peek() != Some(b'"') {
                return Err(self.unexpected());
            }
            let key = self.parse_string()?;
            self.skip_ws();
            self.expect(b':')?;
            let value = self.parse_value()?;
            if fields.iter().any(|(existing, _)| *existing == key) {
                return Err(JsonError::DuplicateKey { key });
            }
            fields.push((key, value));
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                }
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(JsonValue::Object(fields));
                }
                _ => return Err(self.unexpected()),
            }
        }
    }

    fn parse_array(&mut self) -> Result<JsonValue, JsonError> {
        self.pos += 1; // '['
        self.skip_ws();
        if self.consume(b']') {
            return Ok(JsonValue::Array(Vec::new()));
        }
        let mut items = Vec::new();
        loop {
            items.push(self.parse_value()?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => {
                    self.pos += 1;
                }
                Some(b']') => {
                    self.pos += 1;
                    return Ok(JsonValue::Array(items));
                }
                _ => return Err(self.unexpected()),
            }
        }
    }

    fn parse_string(&mut self) -> Result<String, JsonError> {
        self.expect(b'"')?;
        let mut out = String::new();
        loop {
            let Some(byte) = self.peek() else {
                return Err(JsonError::UnexpectedEnd);
            };
            match byte {
                b'"' => {
                    self.pos += 1;
                    return Ok(out);
                }
                b'\\' => {
                    self.pos += 1;
                    let Some(escape) = self.peek() else {
                        return Err(JsonError::UnexpectedEnd);
                    };
                    self.pos += 1;
                    match escape {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{0008}'),
                        b'f' => out.push('\u{000C}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let codepoint = self.parse_hex4()?;
                            if (0xD800..=0xDBFF).contains(&codepoint) {
                                if self.peek() != Some(b'\\')
                                    || self.bytes.get(self.pos + 1) != Some(&b'u')
                                {
                                    return Err(JsonError::LoneSurrogate { pos: self.pos });
                                }
                                self.pos += 2;
                                let low = self.parse_hex4()?;
                                if !(0xDC00..=0xDFFF).contains(&low) {
                                    return Err(JsonError::LoneSurrogate { pos: self.pos });
                                }
                                let combined =
                                    0x10000 + ((codepoint - 0xD800) << 10) + (low - 0xDC00);
                                let ch = char::from_u32(combined)
                                    .ok_or(JsonError::InvalidUnicodeEscape { pos: self.pos })?;
                                out.push(ch);
                            } else if (0xDC00..=0xDFFF).contains(&codepoint) {
                                return Err(JsonError::LoneSurrogate { pos: self.pos });
                            } else {
                                let ch = char::from_u32(codepoint)
                                    .ok_or(JsonError::InvalidUnicodeEscape { pos: self.pos })?;
                                out.push(ch);
                            }
                        }
                        _ => return Err(JsonError::InvalidEscape { pos: self.pos - 1 }),
                    }
                }
                0x00..=0x1F => {
                    return Err(JsonError::UnexpectedChar {
                        pos: self.pos,
                        ch: byte as char,
                    });
                }
                _ => {
                    let len = utf8_sequence_len(byte);
                    if len == 0 || self.pos + len > self.bytes.len() {
                        return Err(JsonError::UnexpectedChar {
                            pos: self.pos,
                            ch: byte as char,
                        });
                    }
                    let slice = &self.bytes[self.pos..self.pos + len];
                    let text =
                        std::str::from_utf8(slice).map_err(|_| JsonError::UnexpectedChar {
                            pos: self.pos,
                            ch: byte as char,
                        })?;
                    out.push(text.chars().next().expect("validated utf8 sequence"));
                    self.pos += len;
                }
            }
        }
    }

    fn parse_hex4(&mut self) -> Result<u32, JsonError> {
        let start = self.pos;
        let mut value: u32 = 0;
        for _ in 0..4 {
            let Some(byte) = self.peek() else {
                return Err(JsonError::InvalidUnicodeEscape { pos: start });
            };
            let digit = match byte {
                b'0'..=b'9' => u32::from(byte - b'0'),
                b'a'..=b'f' => u32::from(byte - b'a') + 10,
                b'A'..=b'F' => u32::from(byte - b'A') + 10,
                _ => return Err(JsonError::InvalidUnicodeEscape { pos: start }),
            };
            value = (value << 4) | digit;
            self.pos += 1;
        }
        Ok(value)
    }

    fn parse_number(&mut self) -> Result<JsonValue, JsonError> {
        let start = self.pos;
        let _negative = self.consume(b'-');
        if !self.peek_digit() {
            return Err(self.unexpected());
        }
        if self.consume(b'0') {
            if self.peek_digit() {
                return Err(JsonError::UnexpectedChar {
                    pos: self.pos,
                    ch: self.peek().unwrap() as char,
                });
            }
        } else {
            while self.peek_digit() {
                self.pos += 1;
            }
        }
        let mut is_float = false;
        if self.consume(b'.') {
            is_float = true;
            if !self.peek_digit() {
                return Err(JsonError::UnexpectedChar {
                    pos: self.pos - 1,
                    ch: '.',
                });
            }
            while self.peek_digit() {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            let exponent_pos = self.pos;
            let exponent_ch = self.peek().unwrap() as char;
            is_float = true;
            self.pos += 1;
            let _ = self.consume(b'+') || self.consume(b'-');
            if !self.peek_digit() {
                return Err(JsonError::UnexpectedChar {
                    pos: exponent_pos,
                    ch: exponent_ch,
                });
            }
            while self.peek_digit() {
                self.pos += 1;
            }
        }
        let text = &self.input[start..self.pos];
        if is_float {
            let number: f64 = text
                .parse()
                .map_err(|_| JsonError::NumberOverflow { pos: start })?;
            if !number.is_finite() {
                return Err(JsonError::NumberOverflow { pos: start });
            }
            Ok(JsonValue::Number(JsonNumber::Float(number)))
        } else {
            let number: i128 = text
                .parse()
                .map_err(|_| JsonError::NumberOverflow { pos: start })?;
            Ok(JsonValue::Number(JsonNumber::Int(number)))
        }
    }
}

fn utf8_sequence_len(byte: u8) -> usize {
    match byte {
        0x00..=0x7F => 1,
        0xC2..=0xDF => 2,
        0xE0..=0xEF => 3,
        0xF0..=0xF4 => 4,
        _ => 0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse_ok(input: &str) -> JsonValue {
        parse(input).unwrap_or_else(|e| panic!("expected {input:?} to parse, got {e}"))
    }

    fn parse_err(input: &str) -> JsonError {
        parse(input).expect_err(&format!("expected {input:?} to fail"))
    }

    #[test]
    fn parses_flat_object_with_all_types() {
        let value = parse_ok(
            r#"{"is_available":true,"active":true,"pid":123,"task_hint":"hello","extra":[1,{"x":null}]}"#,
        );
        let JsonValue::Object(fields) = value else {
            panic!("expected object");
        };
        assert_eq!(fields.len(), 5);
        assert_eq!(
            fields[0],
            ("is_available".to_string(), JsonValue::Bool(true))
        );
        assert_eq!(fields[2].1, JsonValue::Number(JsonNumber::Int(123)));
        assert_eq!(fields[3].1, JsonValue::String("hello".to_string()));
    }

    #[test]
    fn parses_unicode_escapes_and_surrogates() {
        assert_eq!(
            parse_ok(r#""\u4F60\u597D""#),
            JsonValue::String("你好".to_string())
        );
        assert_eq!(
            parse_ok(r#""\uD83D\uDE00""#),
            JsonValue::String("😀".to_string())
        );
        assert_eq!(
            parse_ok(r#""\n\t\"\\\/\b\f\r""#),
            JsonValue::String("\n\t\"\\/\u{0008}\u{000C}\r".to_string())
        );
        assert_eq!(
            parse_ok(r#""中文 ok""#),
            JsonValue::String("中文 ok".to_string())
        );
    }

    #[test]
    fn rejects_bad_escapes_and_surrogates() {
        assert!(matches!(
            parse_err(r#""\q""#),
            JsonError::InvalidEscape { .. }
        ));
        assert!(matches!(
            parse_err(r#""\uD83D""#),
            JsonError::LoneSurrogate { .. }
        ));
        assert!(matches!(
            parse_err(r#""\uDE00""#),
            JsonError::LoneSurrogate { .. }
        ));
        assert!(matches!(
            parse_err(r#""\uD83D\u0041""#),
            JsonError::LoneSurrogate { .. }
        ));
        assert!(matches!(
            parse_err(r#""\uZZZZ""#),
            JsonError::InvalidUnicodeEscape { .. }
        ));
    }

    #[test]
    fn rejects_control_chars_in_strings() {
        assert!(matches!(
            parse_err("\"a\nb\""),
            JsonError::UnexpectedChar { .. }
        ));
    }

    #[test]
    fn parses_numbers_strictly() {
        assert_eq!(parse_ok("42"), JsonValue::Number(JsonNumber::Int(42)));
        assert_eq!(parse_ok("-17"), JsonValue::Number(JsonNumber::Int(-17)));
        assert_eq!(
            parse_ok("12.5e2"),
            JsonValue::Number(JsonNumber::Float(1250.0))
        );
        assert!(matches!(parse_err("01"), JsonError::UnexpectedChar { .. }));
        assert!(matches!(parse_err("1."), JsonError::UnexpectedChar { .. }));
        assert!(matches!(parse_err("1e"), JsonError::UnexpectedChar { .. }));
        assert_eq!(parse_err("1e999"), JsonError::NumberOverflow { pos: 0 });
    }

    #[test]
    fn rejects_duplicate_keys_trailing_data_and_malformed() {
        assert_eq!(
            parse_err(r#"{"a":1,"a":2}"#),
            JsonError::DuplicateKey {
                key: "a".to_string()
            }
        );
        assert!(matches!(
            parse_err(r#"{"a":1} x"#),
            JsonError::TrailingData { .. }
        ));
        assert!(matches!(parse_err(""), JsonError::UnexpectedEnd));
        assert!(matches!(
            parse_err(r#"{"a":}"#),
            JsonError::UnexpectedChar { .. }
        ));
        assert!(matches!(
            parse_err(r#"{"a":1,}"#),
            JsonError::UnexpectedChar { .. }
        ));
        assert!(matches!(
            parse_err(r#"nul"#),
            JsonError::UnexpectedChar { .. }
        ));
        assert!(matches!(parse_err(r#"[1,2"#), JsonError::UnexpectedEnd));
    }

    #[test]
    fn as_u64_rejects_floats_negatives_and_overflow() {
        assert_eq!(JsonNumber::Int(42).as_u64(), Some(42));
        assert_eq!(JsonNumber::Int(-1).as_u64(), None);
        assert_eq!(JsonNumber::Float(42.0).as_u64(), None);
        assert_eq!(JsonNumber::Int(i128::from(u64::MAX) + 1).as_u64(), None);
    }
}
