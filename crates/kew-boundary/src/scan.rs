//! Publication scanning over arbitrary Git object bytes.
//!
//! Only indices, counts, byte ranges and fixed labels cross back to the caller.
//! The caller owns the original bytes and settles blob ranges against the base.

use serde::de::{value::MapAccessDeserializer, MapAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize};
use std::collections::{BTreeMap, HashSet};

const MIN_VALUE_CHARS: usize = 16;
const MAX_KEY_SHAPE_MATCHES: usize = 256;
const MAX_KEY_SHAPE_SETTLEMENTS: usize = 65536;

// Serde also accepts positional arrays for named structs. The protocol
// requires field names at every level, including empty batches.
struct Record<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Record<T> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Fields<T>(std::marker::PhantomData<T>);

        impl<'de, T: Deserialize<'de>> Visitor<'de> for Fields<T> {
            type Value = Record<T>;

            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON object")
            }

            fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<Self::Value, M::Error> {
                T::deserialize(MapAccessDeserializer::new(map)).map(Record)
            }
        }

        deserializer.deserialize_map(Fields(std::marker::PhantomData))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    values: Vec<Record<Credential>>,
    objects: Vec<Record<Object>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Credential {
    #[serde(rename = "name")]
    _name: String,
    value: String,
    // Python supplies its per-character NFKC form when it differs.
    block_value: Option<String>,
}

#[derive(Clone, Copy, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "lowercase", try_from = "String")]
enum Kind {
    Blob,
    Tree,
    Commit,
}

impl TryFrom<String> for Kind {
    type Error = &'static str;

    fn try_from(value: String) -> Result<Self, Self::Error> {
        match value.as_str() {
            "blob" => Ok(Self::Blob),
            "tree" => Ok(Self::Tree),
            "commit" => Ok(Self::Commit),
            _ => Err("invalid object type"),
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Object {
    object_type: Kind,
    content_b64: String,
}

#[derive(Serialize)]
pub struct Report {
    objects: Vec<Matches>,
    overflow: Option<&'static str>,
}

#[derive(Serialize)]
struct Matches {
    object_type: Kind,
    hits: Vec<Hit>,
    shapes: Vec<Span>,
    counts: BTreeMap<&'static str, usize>,
}

#[derive(Serialize)]
struct Hit {
    source: usize,
    encoding: &'static str,
    count: usize,
}

#[derive(Serialize)]
struct Span {
    class_name: &'static str,
    start: usize,
    end: usize,
}

/// Reject the entire request on malformed input. Never expose parser diagnostics.
pub fn scan_bytes(input: &[u8]) -> Option<Report> {
    let Record(request): Record<Request> = serde_json::from_slice(input).ok()?;
    let objects = request
        .objects
        .into_iter()
        .map(|Record(object)| Some((object.object_type, decode(object.content_b64.as_bytes())?)))
        .collect::<Option<Vec<_>>>()?;
    let values = request.values.into_iter().map(|Record(v)| v).collect();
    Some(compute(values, &objects))
}

const STANDARD: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
const URL_SAFE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

const fn inverse(alphabet: &[u8; 64]) -> [u8; 256] {
    let mut table = [u8::MAX; 256];
    let mut i = 0;
    while i < alphabet.len() {
        table[alphabet[i] as usize] = i as u8;
        i += 1;
    }
    table
}

const BASE64: [u8; 256] = inverse(STANDARD);
const BASE64URL: [u8; 256] = inverse(URL_SAFE);

fn decode(input: &[u8]) -> Option<Vec<u8>> {
    if !input.len().is_multiple_of(4) {
        return None;
    }
    let mut bytes = Vec::with_capacity(input.len() / 4 * 3);
    let mut bits = 0;
    let mut buffer = 0u16;
    for (i, &byte) in input.iter().enumerate() {
        if byte == b'=' {
            let padding = &input[i..];
            if !matches!(padding, b"=" | b"==") || buffer != 0 {
                return None;
            }
            break;
        }
        let digit = BASE64[byte as usize];
        if digit == u8::MAX {
            return None;
        }
        buffer = (buffer << 6) | u16::from(digit);
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            bytes.push((buffer >> bits) as u8);
            buffer &= (1 << bits) - 1;
        }
    }
    Some(bytes)
}

fn percent(raw: &[u8], plus: bool) -> Vec<u8> {
    const HEX: &[u8; 16] = b"0123456789ABCDEF";
    let mut out = Vec::new();
    for &byte in raw {
        match byte {
            b' ' if plus => out.push(b'+'),
            b'-' | b'.' | b'_' | b'~' | b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' => out.push(byte),
            _ => out.extend([b'%', HEX[(byte >> 4) as usize], HEX[(byte & 15) as usize]]),
        }
    }
    out
}

// The first and last sextets may also hold bits of adjacent bytes.
// Ignore precisely those bits, preserving all bits of the credential.
struct Block {
    digits: Vec<u8>,
    first_mask: u8,
    last_mask: u8,
    padding: usize,
}

impl Block {
    fn new(raw: &[u8], offset: usize) -> Self {
        let leading = offset * 8 % 6;
        let mut bits = leading;
        let mut buffer = 0u16;
        let mut digits = Vec::new();
        for &byte in raw {
            buffer = (buffer << 8) | u16::from(byte);
            bits += 8;
            while bits >= 6 {
                bits -= 6;
                digits.push(((buffer >> bits) & 63) as u8);
            }
        }
        let trailing = (6 - bits) % 6;
        if bits != 0 {
            digits.push(((buffer << trailing) & 63) as u8);
        }
        Self {
            digits,
            first_mask: if raw.is_empty() { 0 } else { 63 >> leading },
            last_mask: 63 << trailing,
            padding: (3 - (offset + raw.len()) % 3) % 3,
        }
    }

    fn end(&self, bytes: &[u8], table: &[u8; 256]) -> Option<usize> {
        let first = table[bytes[0] as usize];
        if first == u8::MAX || first & self.first_mask != self.digits[0] {
            return None;
        }
        let mut pos = 1;
        for (i, &expected) in self.digits.iter().enumerate().skip(1) {
            let mask = if i + 1 == self.digits.len() {
                self.last_mask
            } else {
                63
            };
            pos = skip_spaces(bytes, pos);
            let actual = table[*bytes.get(pos)? as usize];
            if actual == u8::MAX || actual & mask != expected {
                return None;
            }
            pos += 1;
        }
        for _ in 0..self.padding {
            let next = skip_spaces(bytes, pos);
            if bytes.get(next) != Some(&b'=') {
                break;
            }
            pos = next + 1;
        }
        Some(pos)
    }
}

fn skip_spaces(bytes: &[u8], mut pos: usize) -> usize {
    while matches!(bytes.get(pos), Some(b' ' | b'\t'..=b'\r')) {
        pos += 1;
    }
    pos
}

struct Needles {
    source: usize,
    raw: Vec<u8>,
    hex: Vec<u8>,
    blocks: [Block; 3],
    quoted: Vec<Vec<u8>>,
}

impl Needles {
    fn new(source: usize, credential: Credential) -> Self {
        let raw = credential.value.into_bytes();
        let bytes = credential
            .block_value
            .as_ref()
            .map_or(raw.as_slice(), |s| s.as_bytes());
        let mut quoted = vec![percent(&raw, false), percent(&raw, true)];
        quoted.dedup();
        quoted.retain(|s| s != &raw);
        let hex = bytes
            .iter()
            .flat_map(|b| [b >> 4, b & 15])
            .map(|digit| b"0123456789abcdef"[digit as usize])
            .collect();
        let blocks = std::array::from_fn(|offset| Block::new(bytes, offset));
        Self {
            source,
            raw,
            hex,
            blocks,
            quoted,
        }
    }

    fn scan(&self, bytes: &[u8], hits: &mut Vec<Hit>) {
        let mut seen = HashSet::new();
        let mut record = |encoding, count| {
            if count > 0 {
                hits.push(Hit {
                    source: self.source,
                    encoding,
                    count,
                });
            }
        };
        record("value_raw", literal(bytes, &self.raw, false, &mut seen));
        // A credential made entirely of Unicode format characters normalizes
        // to an empty block. Its hex pattern owns every zero-width match.
        let hex_count = if self.hex.is_empty() {
            bytes.len() + 1
        } else {
            literal(bytes, &self.hex, true, &mut seen)
        };
        record("value_hex", hex_count);
        for (label, table) in [("value_base64", &BASE64), ("value_base64url", &BASE64URL)] {
            let count = self
                .blocks
                .iter()
                .filter(|block| !block.digits.is_empty())
                .map(|block| {
                    occurrences(bytes, block.digits.len(), &mut seen, |rest| {
                        block.end(rest, table)
                    })
                })
                .sum();
            record(label, count);
        }
        record(
            "value_percent",
            self.quoted
                .iter()
                .map(|s| literal(bytes, s, false, &mut seen))
                .sum(),
        );
    }
}

fn literal(bytes: &[u8], needle: &[u8], hex: bool, seen: &mut HashSet<(usize, usize)>) -> usize {
    occurrences(bytes, needle.len(), seen, |rest| {
        let candidate = &rest[..needle.len()];
        if hex {
            candidate.eq_ignore_ascii_case(needle)
        } else {
            candidate == needle
        }
        .then_some(needle.len())
    })
}

// Each pattern finds non-overlapping matches independently. An identical
// range counts only for the first encoding of this particular credential.
fn occurrences(
    bytes: &[u8],
    minimum: usize,
    seen: &mut HashSet<(usize, usize)>,
    match_len: impl Fn(&[u8]) -> Option<usize>,
) -> usize {
    let before = seen.len();
    let mut start = 0;
    while bytes.len() - start >= minimum {
        if let Some(len) = match_len(&bytes[start..]) {
            seen.insert((start, start + len));
            start += len;
        } else {
            start += 1;
        }
    }
    seen.len() - before
}

#[derive(Clone, Copy)]
struct Shape {
    label: &'static str,
    prefixes: &'static [&'static [u8]],
    boundary: bool,
    min: usize,
    extra: &'static [u8],
}

const SHAPES: [Shape; 6] = [
    Shape {
        label: "anthropic_key_shape",
        prefixes: &[b"sk-ant-"],
        boundary: false,
        min: 32,
        extra: b"_-",
    },
    Shape {
        label: "openrouter_key_shape",
        prefixes: &[b"sk-or-v1-"],
        boundary: false,
        min: 16,
        extra: b"",
    },
    Shape {
        label: "github_token_shape",
        prefixes: &[b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_"],
        boundary: true,
        min: 36,
        extra: b"",
    },
    Shape {
        label: "github_token_shape",
        prefixes: &[b"github_pat_"],
        boundary: true,
        min: 60,
        extra: b"_",
    },
    Shape {
        label: "openai_key_shape",
        prefixes: &[b"sk-proj-", b"sk-svcacct-", b"sk-admin-"],
        boundary: true,
        min: 40,
        extra: b"_-",
    },
    Shape {
        label: "openai_key_shape",
        prefixes: &[b"sk-"],
        boundary: true,
        min: 40,
        extra: b"",
    },
];

impl Shape {
    fn end(self, raw: &[u8], start: usize) -> Option<usize> {
        if self.boundary && start > 0 {
            let prior = raw[start - 1];
            if prior.is_ascii_alphanumeric() || prior == b'_' {
                return None;
            }
        }
        let prefix = self.prefixes.iter().find(|p| raw[start..].starts_with(p))?;
        let body = start + prefix.len();
        let length = raw[body..]
            .iter()
            .take_while(|b| b.is_ascii_alphanumeric() || self.extra.contains(b))
            .count();
        (length >= self.min).then_some(body + length)
    }
}

#[derive(Default)]
struct Retained<'a> {
    distinct: HashSet<&'a [u8]>,
    pairs: usize,
    overflow: Option<&'static str>,
}

impl<'a> Retained<'a> {
    fn scan(&mut self, raw: &'a [u8], matches: &mut Matches) {
        let mut local = HashSet::new();
        for rules in SHAPES.chunk_by(|a, b| a.label == b.label) {
            let first = rules[0].prefixes[0][0];
            let mut pos = 0;
            while let Some(offset) = raw[pos..].iter().position(|&b| b == first) {
                let start = pos + offset;
                let Some(end) = rules.iter().find_map(|rule| rule.end(raw, start)) else {
                    pos = start + 1;
                    continue;
                };
                pos = end;
                let class_name = rules[0].label;
                if matches.object_type != Kind::Blob {
                    *matches.counts.entry(class_name).or_default() += 1;
                } else if local.insert(&raw[start..end]) {
                    if !self.retain(&raw[start..end]) {
                        return;
                    }
                    matches.shapes.push(Span {
                        class_name,
                        start,
                        end,
                    });
                }
            }
        }
    }

    fn retain(&mut self, text: &'a [u8]) -> bool {
        if self.distinct.insert(text) && self.distinct.len() > MAX_KEY_SHAPE_MATCHES {
            self.overflow = Some("key_shape_overflow");
        } else if self.pairs >= MAX_KEY_SHAPE_SETTLEMENTS {
            self.overflow = Some("key_shape_settle_overflow");
        } else {
            self.pairs += 1;
        }
        self.overflow.is_none()
    }
}

fn compute(values: Vec<Credential>, objects: &[(Kind, Vec<u8>)]) -> Report {
    let needles: Vec<_> = values
        .into_iter()
        .enumerate()
        .filter(|(_, value)| value.value.chars().count() >= MIN_VALUE_CHARS)
        .map(|(source, value)| Needles::new(source, value))
        .collect();
    let mut retained = Retained::default();
    let mut results = Vec::new();
    for (kind, raw) in objects {
        let mut matches = Matches {
            object_type: *kind,
            hits: vec![],
            shapes: vec![],
            counts: BTreeMap::new(),
        };
        for group in &needles {
            group.scan(raw, &mut matches.hits);
        }
        if *kind != Kind::Blob || retained.overflow.is_none() {
            retained.scan(raw, &mut matches);
        }
        results.push(matches);
    }
    Report {
        objects: results,
        overflow: retained.overflow,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encodings_and_alignments_in_binary_data() {
        let data = b"\xff\0??? >>>/test? +12345\0\
            3f3F3f203e3E3e2f746573743F202b3132333435 \
            %3F%3F%3F%20%3E%3E%3E%2Ftest%3F%20%2B12345 \
            %3F%3F%3F+%3E%3E%3E%2Ftest%3F+%2B12345 \
            Pz8/ID4+Pi90ZXN0PyArMTIzNDV6 \
            eD8/PyA+Pj4vdGVzdD8gKzEyMzQ1eg== \
            eHg/Pz8gPj4+L3Rlc3Q/ICsxMjM0NXo= \
            Pz8_ID4-Pi90ZXN0PyArMTIzNDV6 \
            eD8_PyA-Pj4vdGVzdD8gKzEyMzQ1eg== \
            eHg_Pz8gPj4-\x0b\nL3Rlc3Q_ICsxMjM0NXo=";
        let values = br#"[{"name":"hidden","value":"??? >>>/test? +12345"},{"name":"short","value":"??? >>>/test? +"}]"#;
        let report = compute(
            serde_json::from_slice(values).unwrap(),
            &[(Kind::Blob, data.to_vec())],
        );
        let hits = &report.objects[0].hits;
        assert!(hits.iter().all(|hit| hit.source == 0));
        assert_eq!(
            hits.iter()
                .map(|hit| (hit.encoding, hit.count))
                .collect::<Vec<_>>(),
            [
                ("value_raw", 1),
                ("value_hex", 1),
                ("value_base64", 3),
                ("value_base64url", 3),
                ("value_percent", 2)
            ]
        );
        let output = serde_json::to_string(&report).unwrap();
        assert!(!output.contains("hidden") && !output.contains("test"));
    }

    #[test]
    fn shapes_use_ascii_boundaries_and_per_blob_distinct_strings() {
        let text = format!(
            "xsk-ant-{} xsk-or-v1-{} ghp_{} github_pat_{} sk-svcacct-{} sk-{}",
            "_-".repeat(16),
            "a".repeat(16),
            "0".repeat(36),
            "_".repeat(60),
            "-".repeat(40),
            "z".repeat(40)
        );
        let data = format!(
            "{text} {text} _ghu_{} xsk-admin-{} sk-ant-{}",
            "a".repeat(50),
            "a".repeat(45),
            "b".repeat(31)
        )
        .into_bytes();
        let report = compute(vec![], &[(Kind::Blob, data.clone()), (Kind::Tree, data)]);
        assert_eq!(report.objects[0].shapes.len(), 6);
        assert_eq!(
            report.objects[1].counts,
            BTreeMap::from([
                ("anthropic_key_shape", 2),
                ("openrouter_key_shape", 2),
                ("github_token_shape", 4),
                ("openai_key_shape", 4)
            ])
        );
        assert!(!serde_json::to_string(&report).unwrap().contains("sk-ant"));
    }

    #[test]
    fn both_shape_limits_are_inclusive_and_only_apply_to_blobs() {
        let data = (0..256)
            .map(|i| format!("sk-or-v1-{i:016} "))
            .collect::<String>()
            .into_bytes();
        let mut objects = vec![(Kind::Blob, data.clone()); 256];
        objects.push((Kind::Commit, data.clone()));
        assert!(compute(vec![], &objects).overflow.is_none());
        objects.push((Kind::Blob, data));
        assert_eq!(
            compute(vec![], &objects).overflow,
            Some("key_shape_settle_overflow")
        );
        objects[0].1.extend_from_slice(b"sk-or-v1-");
        objects[0].1.extend_from_slice(b"AAAAAAAAAAAAAAAA");
        assert_eq!(
            compute(vec![], &objects).overflow,
            Some("key_shape_overflow")
        );
    }

    #[test]
    fn strict_json_and_canonical_transport_base64() {
        for bad in [
            "",
            "{}",
            "null",
            "[[],[]]",
            r#"{"values":[["name","value",null]],"objects":[]}"#,
            r#"{"values":[],"objects":[["blob",""]]}"#,
            r#"{"values":[],"objects":[{"object_type":{"blob":null},"content_b64":""}]}"#,
            r#"{"values":[],"objects":[],"extra":0}"#,
            r#"{"values":[],"values":[],"objects":[]}"#,
            r#"{"values":[],"objects":[{"object_type":"blob","content_b64":"","bad":2}]}"#,
            r#"{"values":[],"objects":[]}{}"#,
            r#"{"values":[],"objects":[{"object_type":"other","content_b64":""}]}"#,
        ] {
            assert!(scan_bytes(bad.as_bytes()).is_none());
        }
        for bad in [
            "?", "AA", "AB==", "AA=Z", "AA==AAAA", "____", "A===", "AAA\n",
        ] {
            assert!(decode(bad.as_bytes()).is_none());
        }
        assert_eq!(decode(b"AP8="), Some(vec![0, 255]));
        assert_eq!(decode(b"/w=="), Some(vec![255]));
        assert_eq!(decode(b""), Some(vec![]));
    }
}
