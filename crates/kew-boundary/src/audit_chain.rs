//! Pure SHA-256 hash-chain verifier matching `kew/src/kew/audit_chain.py`.

use crate::canonical::to_python_canonical_json;
use crate::crypto::sha256_hex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub const GENESIS_PREV: &str = "0000000000000000000000000000000000000000000000000000000000000000";
pub const CHAIN_FORMAT_LEGACY: i64 = 1;
pub const CHAIN_FORMAT_ITEM_KEYS: i64 = 2;

#[derive(Debug, Clone, Deserialize)]
pub struct ChainRow {
    pub id: i64,
    pub timestamp: String,
    pub event: String,
    pub run_id: Option<String>,
    pub issue_num: Option<i64>,
    pub repo: Option<String>,
    pub actor_type: Option<String>,
    pub actor_id: Option<String>,
    pub endpoint: Option<String>,
    pub policy_hash: Option<String>,
    pub payload: Option<String>,
    pub prev_hash: Option<String>,
    #[serde(default)]
    pub item_id: Option<String>,
    #[serde(default)]
    pub dedup_key: Option<String>,
    #[serde(default = "default_chain_format")]
    pub chain_format: i64,
}

fn default_chain_format() -> i64 {
    CHAIN_FORMAT_LEGACY
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ChainResult {
    pub ok: bool,
    pub broken_at_id: Option<i64>,
    pub head_hash: Option<String>,
    pub count: usize,
}

/// Compute the exact SHA-256 entry hash matching `kew.audit_chain.entry_hash`.
pub fn entry_hash(row: &ChainRow) -> Result<String, String> {
    let mut slots: Vec<Value> = vec![
        json!(row.id),
        json!(row.timestamp),
        json!(row.event),
        json!(row.run_id),
        json!(row.issue_num),
        json!(row.repo),
        json!(row.actor_type),
        json!(row.actor_id),
        json!(row.endpoint),
        json!(row.policy_hash),
        json!(row.payload),
        json!(row.prev_hash),
    ];
    if row.chain_format != CHAIN_FORMAT_LEGACY {
        let mut extended = Vec::with_capacity(slots.len() + 3);
        extended.push(json!(row.chain_format));
        extended.extend(slots);
        extended.push(json!(row.item_id));
        extended.push(json!(row.dedup_key));
        slots = extended;
    }
    let canonical = to_python_canonical_json(&Value::Array(slots))?;
    Ok(sha256_hex(canonical.as_bytes()))
}

/// Verify an ascending list of audit rows with forward-only chain-format checks.
pub fn verify_chain(rows: &[ChainRow]) -> Result<ChainResult, String> {
    let mut expected_prev = GENESIS_PREV.to_string();
    let mut floor = CHAIN_FORMAT_LEGACY;
    let mut broken_at_id: Option<i64> = None;
    let mut head_hash: Option<String> = None;

    for row in rows {
        let linked = row.prev_hash.as_deref() == Some(expected_prev.as_str());
        let is_known =
            row.chain_format == CHAIN_FORMAT_LEGACY || row.chain_format == CHAIN_FORMAT_ITEM_KEYS;
        let monotonic = is_known && row.chain_format >= floor;
        if broken_at_id.is_none() && !(linked && monotonic) {
            broken_at_id = Some(row.id);
        }
        if is_known && row.chain_format > floor {
            floor = row.chain_format;
        }
        let h = entry_hash(row)?;
        expected_prev = h.clone();
        head_hash = Some(h);
    }

    Ok(ChainResult {
        ok: broken_at_id.is_none(),
        broken_at_id,
        head_hash,
        count: rows.len(),
    })
}

#[cfg(kani)]
mod proofs {
    use super::*;

    #[kani::proof]
    #[kani::unwind(80)]
    fn rejects_tampered_chain() {
        let first = ChainRow {
            id: 1,
            timestamp: "t".into(),
            event: "e".into(),
            run_id: None,
            issue_num: None,
            repo: None,
            actor_type: None,
            actor_id: None,
            endpoint: None,
            policy_hash: None,
            payload: Some("a".into()),
            prev_hash: Some(GENESIS_PREV.into()),
            item_id: None,
            dedup_key: None,
            chain_format: CHAIN_FORMAT_LEGACY,
        };
        let second = ChainRow {
            id: 2,
            prev_hash: Some(entry_hash(&first).unwrap()),
            ..first.clone()
        };
        let mut rows = [first, second];
        assert!(verify_chain(&rows).unwrap().ok);
        if kani::any::<bool>() {
            rows[0].payload = Some("b".into());
        } else {
            let link = rows[1].prev_hash.as_mut().unwrap();
            let pos = usize::from(kani::any::<u8>() % 64);
            let replacement = if link.as_bytes()[pos] == b'0' {
                "1"
            } else {
                "0"
            };
            link.replace_range(pos..pos + 1, replacement);
        }
        let result = verify_chain(&rows).unwrap();
        assert!(!result.ok);
        assert_eq!(result.broken_at_id, Some(2));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_row(id: i64, prev: &str, format: i64) -> ChainRow {
        ChainRow {
            id,
            timestamp: "2026-12-22T00:00:00+00:00".into(),
            event: "dispatch.start".into(),
            run_id: Some("run-1".into()),
            issue_num: Some(42),
            repo: Some("o/r".into()),
            actor_type: Some("host".into()),
            actor_id: Some("kew".into()),
            endpoint: None,
            policy_hash: None,
            payload: Some("{\"k\":\"v\"}".into()),
            prev_hash: Some(prev.into()),
            item_id: Some("42".into()),
            dedup_key: None,
            chain_format: format,
        }
    }

    #[test]
    fn valid_chain_upgrades_format_and_rejects_downgrade() {
        let r1 = sample_row(1, GENESIS_PREV, CHAIN_FORMAT_LEGACY);
        let h1 = entry_hash(&r1).unwrap();
        let r2 = sample_row(2, &h1, CHAIN_FORMAT_ITEM_KEYS);
        let h2 = entry_hash(&r2).unwrap();
        let ok = verify_chain(&[r1.clone(), r2.clone()]).unwrap();
        assert!(ok.ok);
        assert_eq!(ok.head_hash.as_deref(), Some(h2.as_str()));

        let r3_downgrade = sample_row(3, &h2, CHAIN_FORMAT_LEGACY);
        let bad = verify_chain(&[r1, r2, r3_downgrade]).unwrap();
        assert!(!bad.ok);
        assert_eq!(bad.broken_at_id, Some(3));
    }
}
