//! Exact canonical JSON serialization matching Python's
//! `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`.

use serde_json::Value;
use std::collections::BTreeMap;
use std::fmt::Write as _;

/// Serialize a JSON value identically to Python's canonical `json.dumps` with
/// `sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=True`, and
/// `allow_nan=False`.
pub fn to_python_canonical_json(value: &Value) -> Result<String, String> {
    let mut out = String::new();
    write_value(value, &mut out)?;
    Ok(out)
}

fn write_value(value: &Value, out: &mut String) -> Result<(), String> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(num) => {
            if let Some(i) = num.as_i64() {
                let _ = write!(out, "{i}");
            } else if let Some(u) = num.as_u64() {
                let _ = write!(out, "{u}");
            } else {
                return Err("canonical signing payloads forbid floating-point numbers".into());
            }
        }
        Value::String(s) => write_ascii_escaped_string(s, out),
        Value::Array(items) => {
            out.push('[');
            for (idx, item) in items.iter().enumerate() {
                if idx > 0 {
                    out.push(',');
                }
                write_value(item, out)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            let sorted: BTreeMap<&String, &Value> = map.iter().collect();
            for (idx, (k, v)) in sorted.into_iter().enumerate() {
                if idx > 0 {
                    out.push(',');
                }
                write_ascii_escaped_string(k, out);
                out.push(':');
                write_value(v, out)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

fn write_ascii_escaped_string(s: &str, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c if (c as u32) < 0x7f => out.push(c),
            c if (c as u32) <= 0xffff => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => {
                let mut units = [0u16; 2];
                for unit in c.encode_utf16(&mut units) {
                    let _ = write!(out, "\\u{:04x}", *unit);
                }
            }
        }
    }
    out.push('"');
}

#[cfg(kani)]
mod proofs {
    use super::*;

    #[kani::proof]
    #[kani::unwind(40)]
    fn canonical_round_trip() {
        let ch = char::from(kani::any::<u8>());
        let flag: bool = kani::any();
        let value = serde_json::json!({"z": [flag, null], "a": ch.to_string()});
        let encoded = to_python_canonical_json(&value).unwrap();
        let decoded: Value = serde_json::from_str(&encoded).unwrap();
        assert_eq!(decoded, value);
        assert_eq!(to_python_canonical_json(&decoded).unwrap(), encoded);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn sorts_keys_and_escapes_unicode_like_python() {
        let val = json!({
            "b": "héllo 🌍",
            "a": [1, null, true, "\x07\x7f"]
        });
        let encoded = to_python_canonical_json(&val).expect("canonical json");
        assert_eq!(
            encoded,
            r#"{"a":[1,null,true,"\u0007\u007f"],"b":"h\u00e9llo \ud83c\udf0d"}"#
        );
    }

    #[test]
    fn rejects_floats() {
        let val = json!({"x": 1.5});
        assert!(to_python_canonical_json(&val).is_err());
    }
}
