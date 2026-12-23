//! Adapter delegating `model-eol/0.1` feed validation and 5-step lifecycle
//! evaluation to the zero-dependency `model-eol-scan` crate.

use crate::timestamp::parse_rfc3339_micros;
use model_eol_scan::feed::{
    evaluate_feed_registry_rows, parse_and_validate_feed, EvalOptions,
    RegistryRow as UpstreamRegistryRow,
};
use serde::Serialize;
use std::time::{SystemTime, UNIX_EPOCH};

const DAY_MICROS: i64 = 86_400_000_000;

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

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Evidence {
    pub kind: &'static str,
    pub url: String,
    pub checked_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RegistryRow {
    pub id: String,
    pub provider: String,
    pub status: &'static str,
    pub shutdown: Option<String>,
    pub replacement: Option<String>,
    pub date_precision: Option<String>,
    pub evidence: Vec<Evidence>,
}

impl From<UpstreamRegistryRow> for RegistryRow {
    fn from(row: UpstreamRegistryRow) -> Self {
        Self {
            id: row.id,
            provider: row.provider,
            status: row.status.as_str(),
            shutdown: row.shutdown,
            replacement: row.replacement,
            date_precision: row.date_precision,
            evidence: row
                .evidence
                .into_iter()
                .map(|ev| Evidence {
                    kind: ev.kind,
                    url: ev.url,
                    checked_at: ev.checked_at,
                })
                .collect(),
        }
    }
}

fn format_upstream_error(json_str: &str, message: String) -> String {
    if message.starts_with("spec:") {
        return format!("not a model-eol/0.1 feed: {message}");
    }
    if message.contains("more than one day after the current time") {
        return format!("{message} (more than 24h in the future)");
    }
    let normalized = if message.contains("calendar date") && !message.contains("ISO YYYY-MM-DD") {
        format!("{message} (expected ISO YYYY-MM-DD)")
    } else {
        message
    };
    if let Some(rest) = normalized.strip_prefix("models[") {
        if let Some(idx_str) = rest.split(']').next() {
            if let Ok(idx) = idx_str.parse::<usize>() {
                if let Ok(val) = serde_json::from_str::<serde_json::Value>(json_str) {
                    if let Some(id) = val
                        .get("models")
                        .and_then(|m| m.get(idx))
                        .and_then(|row| row.get("id"))
                        .and_then(|id| id.as_str())
                    {
                        return format!("row {id:?}: {normalized}");
                    }
                }
            }
        }
    }
    normalized
}

pub fn evaluate_str(json_str: &str, options: &Options) -> Result<Vec<RegistryRow>, String> {
    let now_ms = options.now.div_euclid(1_000);
    let feed = parse_and_validate_feed(json_str, Some(now_ms), true)
        .map_err(|err| format_upstream_error(json_str, err.to_string()))?;
    let generated_micros = parse_rfc3339_micros(&feed.generated)
        .map_err(|err| format!("generated timestamp invalid: {err}"))?;
    if generated_micros > options.now.saturating_add(DAY_MICROS) {
        return Err("generated timestamp is more than 24h in the future".into());
    }
    let eval_opts = EvalOptions {
        via: options.via.clone(),
        days: options.days,
        now_ms,
        require_https_evidence: !options.allow_http_evidence,
    };
    let rows = evaluate_feed_registry_rows(&feed, &eval_opts)
        .map_err(|err| format_upstream_error(json_str, err.to_string()))?;
    Ok(rows.into_iter().map(RegistryRow::from).collect())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    fn options() -> Options {
        Options {
            now: parse_rfc3339_micros("2024-02-29T23:10:00.123456Z").unwrap(),
            ..Options::default()
        }
    }

    fn feed_json(models: Value) -> String {
        json!({
            "spec": "model-eol/0.1",
            "publisher": "Example",
            "generated": "2024-03-01T00:10:00.123456789+01:00",
            "source": "https://example.org/feed",
            "models": models
        })
        .to_string()
    }

    #[test]
    fn shutdown_day_is_inclusive_and_tentative_dates_never_retire() {
        let payload = feed_json(json!([
            {"id":"yesterday","shutdown":"2024-02-28"},
            {"id":"today","shutdown":"2024-02-29"},
            {"id":"watch","announced":"2024-02-29"},
            {"id":"estimate","shutdown":"2020-01-01","date_precision":"tentative"},
            {"id":"later","shutdown":"2024-06-01"},
            {"id":"active"},
            {"id":"limit","shutdown":"2024-05-29"}
        ]));
        let rows = evaluate_str(&payload, &options()).unwrap();
        let statuses: Vec<_> = rows.iter().map(|r| (r.id.as_str(), r.status)).collect();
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
        let mut payload = json!({
            "spec": "model-eol/0.1",
            "publisher": "Example",
            "generated": "2024-03-01T00:10:00.123456789+01:00",
            "source": "http://example.org",
            "models": [{
                "id": "z",
                "aliases": ["a"],
                "replacement_options": ["new", "alternative"],
                "shutdown": "2020-01-01",
                "source": "https://example.org/m",
                "distributions": [
                    {"via": "x", "status": "active"},
                    {"via": "y", "status": "retired"}
                ]
            }]
        });
        let mut opts = options();
        opts.via = Some("x".into());
        let rows = evaluate_str(&payload.to_string(), &opts).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].id, "a");
        assert_eq!(rows[1].id, "z");
        for row in rows {
            assert_eq!(row.status, "ok");
            assert_eq!(row.shutdown, None);
            assert_eq!(row.provider, "example");
            assert_eq!(row.replacement.as_deref(), Some("new"));
            assert_eq!(row.evidence[0].url, "https://example.org/m");
            assert_eq!(row.evidence[0].checked_at, "2024-02-29");
        }
        payload["generated"] = json!("2024-03-01T23:10:00.123457Z");
        assert!(evaluate_str(&payload.to_string(), &opts).is_err());
    }
}
