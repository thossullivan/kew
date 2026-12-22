//! Strict model-eol/0.1 feed validation and lifecycle evaluation.

use crate::timestamp::{civil_from_days, parse_iso_date, parse_rfc3339_micros};
use serde::Serialize;
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::time::{SystemTime, UNIX_EPOCH};

const DAY: i64 = 86_400_000_000;
type Fields = Map<String, Value>;

pub struct Options {
    pub via: Option<String>,
    pub days: i64,
    /// UTC microseconds since the Unix epoch.
    pub now: i64,
    pub allow_http_evidence: bool,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            via: None,
            days: 90,
            now: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_micros() as i64,
            allow_http_evidence: false,
        }
    }
}

#[derive(Serialize)]
pub struct Evidence<'a> {
    pub kind: &'static str,
    pub url: &'a str,
    pub checked_at: String,
}

#[derive(Serialize)]
pub struct RegistryRow<'a> {
    pub id: &'a str,
    pub provider: String,
    pub status: &'static str,
    pub shutdown: Option<&'a str>,
    pub replacement: Option<&'a str>,
    pub date_precision: Option<&'a str>,
    pub evidence: Vec<Evidence<'a>>,
}

fn fields<'a>(value: &'a Value, allowed: &[&str]) -> Result<&'a Fields, String> {
    let obj = value.as_object().ok_or("expected a JSON object")?;
    if let Some(key) = obj.keys().find(|key| !allowed.contains(&key.as_str())) {
        return Err(format!("unexpected field {key:?}"));
    }
    Ok(obj)
}

fn text<'a>(value: Option<&'a Value>, key: &str, limit: usize) -> Result<&'a str, String> {
    let s = value
        .and_then(Value::as_str)
        .ok_or_else(|| format!("{key} must be a string"))?;
    if s.is_empty() || s.chars().any(char::is_control) || s.chars().count() > limit {
        return Err(format!("invalid {key}"));
    }
    Ok(s)
}

fn note(obj: &Fields, key: &str) -> Result<(), String> {
    if let Some(value) = obj.get(key) {
        if value.as_str() != Some("") {
            text(Some(value), key, 4096)?;
        }
    }
    Ok(())
}

fn source(obj: &Fields) -> Result<Option<&str>, String> {
    let Some(value) = obj.get("source") else {
        return Ok(None);
    };
    let url = text(Some(value), "source", 4096)?;
    if !url.split_once(':').is_some_and(|(scheme, _)| {
        scheme.eq_ignore_ascii_case("http") || scheme.eq_ignore_ascii_case("https")
    }) {
        return Err("source must be an http(s) URL".into());
    }
    Ok(Some(url))
}

fn model_id(value: &Value) -> Result<&str, String> {
    let id = text(Some(value), "model id", 256)?;
    if !id.as_bytes()[0].is_ascii_alphanumeric()
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
    {
        return Err(format!("invalid model id {id:?}"));
    }
    Ok(id)
}

fn id_list<'a>(obj: &'a Fields, key: &str) -> Result<Vec<&'a str>, String> {
    let Some(value) = obj.get(key) else {
        return Ok(Vec::new());
    };
    let ids = value
        .as_array()
        .filter(|v| !v.is_empty())
        .ok_or_else(|| format!("{key} must be a nonempty array"))?;
    ids.iter().map(model_id).collect()
}

fn replacement(obj: &Fields) -> Result<Option<&str>, String> {
    if let Some(single) = obj.get("replacement") {
        if obj.contains_key("replacement_options") {
            return Err("cannot declare both replacement and replacement_options".into());
        }
        return model_id(single).map(Some);
    }
    Ok(id_list(obj, "replacement_options")?.first().copied())
}

fn date<'a>(obj: &'a Fields, key: &str) -> Result<Option<(&'a str, i64)>, String> {
    let Some(value) = obj.get(key) else {
        return Ok(None);
    };
    let raw = text(Some(value), key, 10)?;
    let day = parse_iso_date(raw).map_err(|_| format!("{key} must be an ISO YYYY-MM-DD date"))?;
    Ok(Some((raw, day)))
}

struct Clock<'a> {
    shutdown: Option<(&'a str, i64)>,
    announced: bool,
    precision: Option<&'a str>,
    retired: bool,
    source: Option<&'a str>,
}

impl<'a> Clock<'a> {
    fn parse(obj: &'a Fields) -> Result<Self, String> {
        let announced = date(obj, "announced")?;
        let shutdown = date(obj, "shutdown")?;
        if let (Some((_, start)), Some((_, end))) = (announced, shutdown) {
            if end < start {
                return Err("shutdown precedes announced".into());
            }
        }
        let precision = obj
            .get("date_precision")
            .map(|v| text(Some(v), "date_precision", 32))
            .transpose()?;
        if !matches!(precision, None | Some("exact" | "earliest" | "tentative")) {
            return Err("invalid date_precision".into());
        }
        let status = obj
            .get("status")
            .map(|v| text(Some(v), "status", 4096))
            .transpose()?;
        if !matches!(
            status,
            None | Some("active" | "legacy" | "extended-access" | "retired")
        ) {
            return Err("invalid distribution status".into());
        }
        let retired = status == Some("retired");
        if precision == Some("tentative") && (shutdown.is_none() || announced.is_some() || retired)
        {
            return Err("tentative dates require shutdown and forbid announced or retired".into());
        }
        Ok(Self {
            shutdown,
            announced: announced.is_some(),
            precision,
            retired,
            source: source(obj)?,
        })
    }

    fn status(&self, options: &Options) -> &'static str {
        if self.retired {
            return "retired";
        }
        let Some((_, target)) = self.shutdown else {
            return if self.announced { "watch" } else { "ok" };
        };
        if self.precision == Some("tentative") {
            return "scheduled";
        }
        // Ceiling the interval to midnight equals subtracting the UTC calendar days.
        let remaining = target - options.now.div_euclid(DAY);
        if remaining < 0 {
            "retired"
        } else if remaining <= options.days {
            "retiring"
        } else {
            "scheduled"
        }
    }
}

fn resolve_channel<'a>(obj: &'a Fields, via: Option<&str>) -> Result<Clock<'a>, String> {
    let base = Clock::parse(obj)?;
    let Some(value) = obj.get("distributions") else {
        return Ok(base);
    };
    let distributions = value.as_array().ok_or("distributions must be an array")?;
    let mut selected = None;
    for item in distributions {
        let dist = fields(
            item,
            &[
                "via",
                "announced",
                "shutdown",
                "date_precision",
                "status",
                "source",
            ],
        )?;
        let channel = text(dist.get("via"), "via", 256)?;
        let mut clock = Clock::parse(dist)?;
        if selected.is_none() && Some(channel) == via {
            clock.source = clock.source.or(base.source);
            selected = Some(clock);
        }
    }
    Ok(selected.unwrap_or(base))
}

struct Feed<'a> {
    provider: String,
    checked_at: String,
    source: Option<&'a str>,
    models: &'a [Value],
}

impl<'a> Feed<'a> {
    fn parse(payload: &'a Value, now: i64) -> Result<Self, String> {
        let root = fields(
            payload,
            &[
                "spec",
                "publisher",
                "generated",
                "models",
                "source",
                "note",
                "policy",
            ],
        )?;
        if root.get("spec").and_then(Value::as_str) != Some("model-eol/0.1") {
            return Err("not a model-eol/0.1 feed".into());
        }
        let provider = text(root.get("publisher"), "publisher", 256)?.to_lowercase();
        let generated = parse_rfc3339_micros(text(root.get("generated"), "generated", 64)?)
            .map_err(|e| format!("generated must be an RFC 3339 timestamp: {e}"))?;
        if generated > now.saturating_add(DAY) {
            return Err("feed generated is more than 24h in the future".into());
        }
        let (y, m, d) = civil_from_days(generated.div_euclid(DAY));
        note(root, "note")?;
        if let Some(value) = root.get("policy") {
            let policy = fields(value, &["min_notice_days", "source"])?;
            if !matches!(
                policy.get("min_notice_days").and_then(Value::as_u64),
                Some(0..=9_007_199_254_740_991)
            ) {
                return Err("invalid policy min_notice_days".into());
            }
            source(policy)?.ok_or("missing policy source")?;
        }
        Ok(Self {
            provider,
            checked_at: format!("{y:04}-{m:02}-{d:02}"),
            source: source(root)?,
            models: root
                .get("models")
                .and_then(Value::as_array)
                .ok_or("models must be an array")?,
        })
    }

    fn model_rows(
        &self,
        model: &'a Value,
        id: &'a str,
        options: &Options,
    ) -> Result<Vec<RegistryRow<'a>>, String> {
        let obj = fields(
            model,
            &[
                "id",
                "aliases",
                "announced",
                "shutdown",
                "date_precision",
                "replacement",
                "replacement_options",
                "replacement_note",
                "notes",
                "source",
                "distributions",
            ],
        )?;
        note(obj, "notes")?;
        note(obj, "replacement_note")?;
        let aliases = id_list(obj, "aliases")?;
        let replacement = replacement(obj)?;
        let clock = resolve_channel(obj, options.via.as_deref())?;
        let url = clock.source.or(self.source);
        if !options.allow_http_evidence && url.is_some_and(|u| !u.starts_with("https://")) {
            return Err("evidence url must be https".into());
        }
        let status = clock.status(options);
        Ok(std::iter::once(id)
            .chain(aliases)
            .map(|name| RegistryRow {
                id: name,
                provider: self.provider.clone(),
                status,
                shutdown: clock.shutdown.map(|(raw, _)| raw),
                replacement,
                date_precision: clock.precision,
                evidence: url
                    .into_iter()
                    .map(|url| Evidence {
                        kind: "provider-lifecycle-doc",
                        url,
                        checked_at: self.checked_at.clone(),
                    })
                    .collect(),
            })
            .collect())
    }
}

/// Validate the whole feed and expand identifiers and aliases in lexical order.
pub fn evaluate<'a>(payload: &'a Value, options: &Options) -> Result<Vec<RegistryRow<'a>>, String> {
    let feed = Feed::parse(payload, options.now)?;
    let mut rows = Vec::new();
    let mut seen = HashSet::new();
    for model in feed.models {
        let id = model_id(model.get("id").ok_or("missing model id")?)?;
        for row in feed
            .model_rows(model, id, options)
            .map_err(|e| format!("{id}: {e}"))?
        {
            if !seen.insert(row.id) {
                return Err(format!("duplicate model key {:?}", row.id));
            }
            rows.push(row);
        }
    }
    rows.sort_unstable_by_key(|row| row.id);
    Ok(rows)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn options() -> Options {
        Options {
            now: parse_rfc3339_micros("2024-03-01T00:10:00.123456+01:00").unwrap(),
            ..Options::default()
        }
    }

    fn feed(models: Value) -> Value {
        json!({
            "spec": "model-eol/0.1", "publisher": "Example",
            "generated": "2024-03-01T00:10:00.123456789+01:00",
            "models": models
        })
    }

    #[test]
    fn shutdown_day_is_inclusive_and_tentative_dates_never_retire() {
        let payload = feed(json!([
            {"id":"yesterday","shutdown":"2024-02-28"},
            {"id":"today","shutdown":"2024-02-29"},
            {"id":"watch","announced":"2024-02-29"},
            {"id":"estimate","shutdown":"2020-01-01","date_precision":"tentative"},
            {"id":"later","shutdown":"2024-06-01"},
            {"id":"active"},
            {"id":"limit","shutdown":"2024-05-29"}
        ]));
        let rows = evaluate(&payload, &options()).unwrap();
        let statuses: Vec<_> = rows.iter().map(|r| (r.id, r.status)).collect();
        assert_eq!(
            statuses,
            [
                ("active", "ok"),
                ("estimate", "scheduled"),
                ("later", "scheduled"),
                ("limit", "retiring"),
                ("today", "retiring"),
                ("watch", "watch"),
                ("yesterday", "retired")
            ]
        );
    }

    #[test]
    fn first_matching_distribution_replaces_dates_and_inherits_evidence() {
        let mut payload = feed(json!([{
            "id":"z", "aliases":["a"], "replacement_options":["new","alternative"],
            "shutdown":"2020-01-01", "source":"https://example.org/m",
            "distributions":[{"via":"x","status":"active"},{"via":"x","status":"retired"}]
        }]));
        payload["source"] = json!("http://example.org");
        let mut opts = options();
        opts.via = Some("x".into());
        let rows = evaluate(&payload, &opts).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].id, "a");
        assert_eq!(rows[1].id, "z");
        for row in rows {
            assert_eq!(row.status, "ok");
            assert_eq!(row.shutdown, None);
            assert_eq!(row.provider, "example");
            assert_eq!(row.replacement, Some("new"));
            assert_eq!(row.evidence[0].url, "https://example.org/m");
            assert_eq!(row.evidence[0].checked_at, "2024-02-29");
        }
    }

    #[test]
    fn generated_allows_exactly_one_day_of_clock_skew() {
        let mut payload = feed(json!([]));
        payload["generated"] = json!("2024-03-01T23:10:00.123456Z");
        assert!(evaluate(&payload, &options()).is_ok());
        for bad in [
            "2024-03-01T23:10:00.123457Z",
            "2023-02-29T00:00:00Z",
            "2024-01-01 00:00:00Z",
            "2024-01-01T00:00:00+0000",
            "2024-01-01T00:00:00z",
            "2024-01-01T00:00:00",
            "2024-01-01T00:00:00.ÉZ",
            "0000-01-01T00:00:00Z",
        ] {
            payload["generated"] = json!(bad);
            assert!(evaluate(&payload, &options()).is_err(), "{bad}");
        }
    }

    #[test]
    fn rejects_invalid_optional_fields_even_on_unselected_channels() {
        for bad in [
            json!({"id":"a/b"}),
            json!({"id":"a","aliases":[]}),
            json!({"id":"a","aliases":["a"]}),
            json!({"id":"a","notes":null}),
            json!({"id":"a","shutdown":"2024-2-29"}),
            json!({"id":"a","extra":0}),
            json!({"id":"a","announced":"2024-01-02","shutdown":"2024-01-01"}),
            json!({"id":"a","date_precision":"unknown"}),
            json!({"id":"a","date_precision":"tentative"}),
            json!({"id":"a","replacement":"b","replacement_options":["b"]}),
            json!({"id":"a","distributions":[{"via":"x","extra":1}]}),
            json!({"id":"a","distributions":[{"via":"x","status":"retiring"}]}),
            json!({"id":"a","distributions":[{"via":"x","source":"https://a\u{85}b"}]}),
            json!({"id":"a","distributions":[{"via":"x","shutdown":"2020-02-02",
                "date_precision":"tentative","status":"retired"}]}),
        ] {
            assert!(evaluate(&feed(json!([bad])), &options()).is_err(), "{bad}");
        }
    }

    #[test]
    fn policy_requires_a_safe_nonnegative_integer_and_url() {
        let mut payload = feed(json!([]));
        for bad in [
            json!(true),
            json!(1.0),
            json!(-1),
            json!(9007199254740992u64),
        ] {
            payload["policy"] = json!({"source":"https://a","min_notice_days":bad});
            assert!(evaluate(&payload, &options()).is_err(), "{bad}");
        }
    }
}
