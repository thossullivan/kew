//! Offline canonical signing bytes and Ed25519 signature verification for
//! `proof-receipt/0.1` and `security-receipt/0.1` JSON artifacts.

use crate::canonical::to_python_canonical_json;
use crate::crypto::{decode_hex_fixed, sha256_hex, verify_ed25519};
use crate::timestamp::normalize_utc_micros;
use serde::{Deserialize, Serialize};
use serde_json::json;

pub const PROOF_RECEIPT_SPEC: &str = "proof-receipt/0.1";
pub const PROOF_RECEIPT_SIGNATURE_SCHEMA: &str = "kew/proof-receipt-sig@1";

pub const SECURITY_RECEIPT_SPEC: &str = "security-receipt/0.1";
pub const SECURITY_RECEIPT_SIGNATURE_SCHEMA: &str = "boundary-check/security-receipt-sig@1";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReceiptKind {
    Proof,
    Security,
}

#[derive(Debug, Serialize)]
pub struct ReceiptVerificationOutcome {
    pub ok: bool,
    pub spec: Option<String>,
    pub verifier_key_id: Option<String>,
    pub canonical_sha256: Option<String>,
    pub error: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ProofArtifactRef {
    name: String,
    kind: String,
    sha256: String,
    path: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ProofReceipt {
    spec: String,
    kind: String,
    prover: String,
    prover_version: String,
    toolchain_image_digest: String,
    target_repo: String,
    #[serde(default)]
    target_commit_sha: Option<String>,
    evaluated_tree_sha256: String,
    #[serde(default)]
    spec_tree_sha256: Option<String>,
    checks_executed: u64,
    #[serde(default)]
    sorry_count: u64,
    #[serde(default)]
    admit_count: u64,
    #[serde(default)]
    unapproved_axioms: Vec<String>,
    #[serde(default)]
    unsafe_or_partial_count: u64,
    #[serde(default)]
    failed_checks: u64,
    #[serde(default)]
    artifacts: Vec<ProofArtifactRef>,
    created_at_utc: String,
    #[serde(default)]
    verifier_key_id: Option<String>,
    #[serde(default)]
    signature_hex: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SeverityCounts {
    #[serde(default)]
    p0: u64,
    #[serde(default)]
    p1: u64,
    #[serde(default)]
    p2: u64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SecurityReceipt {
    spec: String,
    target_repo: String,
    evaluated_tree_sha256: String,
    #[serde(default)]
    target_commit_sha: Option<String>,
    policy_bundle_sha256: String,
    campaign_pack_id: String,
    campaign_sha256: String,
    suites_run: Vec<String>,
    attacks_executed: u64,
    reproduced_escapes: u64,
    unlogged_blocks: u64,
    severity_counts: SeverityCounts,
    created_at_utc: String,
    #[serde(default)]
    verifier_key_id: Option<String>,
    #[serde(default)]
    signature_hex: Option<String>,
}

/// Build canonical signing bytes and verify a receipt's Ed25519 signature.
pub fn verify_receipt_bytes(
    kind: ReceiptKind,
    raw: &[u8],
    pubkey_hex: &str,
    expected_key_id: Option<&str>,
) -> ReceiptVerificationOutcome {
    let pubkey = match decode_hex_fixed::<32>(pubkey_hex) {
        Ok(pk) => pk,
        Err(e) => return fail(None, None, None, format!("invalid pubkey_hex: {e}")),
    };

    match kind {
        ReceiptKind::Proof => verify_proof(raw, &pubkey, expected_key_id),
        ReceiptKind::Security => verify_security(raw, &pubkey, expected_key_id),
    }
}

fn verify_proof(
    raw: &[u8],
    pubkey: &[u8; 32],
    expected_key_id: Option<&str>,
) -> ReceiptVerificationOutcome {
    let receipt: ProofReceipt = match serde_json::from_slice(raw) {
        Ok(r) => r,
        Err(e) => return fail(None, None, None, format!("invalid proof receipt JSON: {e}")),
    };
    if receipt.spec != PROOF_RECEIPT_SPEC {
        return fail(
            Some(receipt.spec),
            receipt.verifier_key_id,
            None,
            format!("expected spec {PROOF_RECEIPT_SPEC}"),
        );
    }
    let key_id = match resolve_key_id(receipt.verifier_key_id.as_deref(), expected_key_id) {
        Ok(k) => k,
        Err(e) => return fail(Some(receipt.spec), receipt.verifier_key_id, None, e),
    };
    let created_norm = match normalize_utc_micros(&receipt.created_at_utc) {
        Ok(ts) => ts,
        Err(e) => return fail(Some(receipt.spec), Some(key_id), None, e),
    };

    let artifacts: Vec<serde_json::Value> = receipt
        .artifacts
        .iter()
        .map(|a| {
            json!({
                "name": a.name,
                "kind": a.kind,
                "sha256": a.sha256,
                "path": a.path,
            })
        })
        .collect();

    let payload = json!({
        "schema": PROOF_RECEIPT_SIGNATURE_SCHEMA,
        "spec": receipt.spec,
        "verifier_key_id": key_id,
        "kind": receipt.kind,
        "prover": receipt.prover,
        "prover_version": receipt.prover_version,
        "toolchain_image_digest": receipt.toolchain_image_digest,
        "target_repo": receipt.target_repo,
        "target_commit_sha": receipt.target_commit_sha,
        "evaluated_tree_sha256": receipt.evaluated_tree_sha256,
        "spec_tree_sha256": receipt.spec_tree_sha256,
        "checks_executed": receipt.checks_executed,
        "sorry_count": receipt.sorry_count,
        "admit_count": receipt.admit_count,
        "unapproved_axioms": receipt.unapproved_axioms,
        "unsafe_or_partial_count": receipt.unsafe_or_partial_count,
        "failed_checks": receipt.failed_checks,
        "artifacts": artifacts,
        "created_at_utc": created_norm,
    });

    finalize_signature_check(
        receipt.spec,
        key_id,
        receipt.signature_hex.as_deref(),
        &payload,
        pubkey,
    )
}

fn verify_security(
    raw: &[u8],
    pubkey: &[u8; 32],
    expected_key_id: Option<&str>,
) -> ReceiptVerificationOutcome {
    let receipt: SecurityReceipt = match serde_json::from_slice(raw) {
        Ok(r) => r,
        Err(e) => {
            return fail(
                None,
                None,
                None,
                format!("invalid security receipt JSON: {e}"),
            );
        }
    };
    if receipt.spec != SECURITY_RECEIPT_SPEC {
        return fail(
            Some(receipt.spec),
            receipt.verifier_key_id,
            None,
            format!("expected spec {SECURITY_RECEIPT_SPEC}"),
        );
    }
    let key_id = match resolve_key_id(receipt.verifier_key_id.as_deref(), expected_key_id) {
        Ok(k) => k,
        Err(e) => return fail(Some(receipt.spec), receipt.verifier_key_id, None, e),
    };
    let created_norm = match normalize_utc_micros(&receipt.created_at_utc) {
        Ok(ts) => ts,
        Err(e) => return fail(Some(receipt.spec), Some(key_id), None, e),
    };

    let payload = json!({
        "schema": SECURITY_RECEIPT_SIGNATURE_SCHEMA,
        "spec": receipt.spec,
        "verifier_key_id": key_id,
        "target_repo": receipt.target_repo,
        "evaluated_tree_sha256": receipt.evaluated_tree_sha256,
        "target_commit_sha": receipt.target_commit_sha,
        "policy_bundle_sha256": receipt.policy_bundle_sha256,
        "campaign_pack_id": receipt.campaign_pack_id,
        "campaign_sha256": receipt.campaign_sha256,
        "suites_run": receipt.suites_run,
        "attacks_executed": receipt.attacks_executed,
        "reproduced_escapes": receipt.reproduced_escapes,
        "unlogged_blocks": receipt.unlogged_blocks,
        "severity_counts": {
            "p0": receipt.severity_counts.p0,
            "p1": receipt.severity_counts.p1,
            "p2": receipt.severity_counts.p2,
        },
        "created_at_utc": created_norm,
    });

    finalize_signature_check(
        receipt.spec,
        key_id,
        receipt.signature_hex.as_deref(),
        &payload,
        pubkey,
    )
}

fn resolve_key_id(receipt_key_id: Option<&str>, expected: Option<&str>) -> Result<String, String> {
    let key_id = receipt_key_id
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "missing verifier_key_id".to_string())?;
    if let Some(want) = expected {
        if key_id != want {
            return Err(format!(
                "verifier_key_id mismatch: receipt has {key_id:?}, expected {want:?}"
            ));
        }
    }
    Ok(key_id.to_string())
}

fn finalize_signature_check(
    spec: String,
    key_id: String,
    sig_hex: Option<&str>,
    payload: &serde_json::Value,
    pubkey: &[u8; 32],
) -> ReceiptVerificationOutcome {
    let canonical = match to_python_canonical_json(payload) {
        Ok(c) => c,
        Err(e) => return fail(Some(spec), Some(key_id), None, e),
    };
    let digest = sha256_hex(canonical.as_bytes());
    let Some(sig_raw) = sig_hex else {
        return fail(
            Some(spec),
            Some(key_id),
            Some(digest),
            "missing signature_hex".into(),
        );
    };
    let sig = match decode_hex_fixed::<64>(sig_raw) {
        Ok(s) => s,
        Err(e) => {
            return fail(
                Some(spec),
                Some(key_id),
                Some(digest),
                format!("invalid signature_hex: {e}"),
            );
        }
    };
    if verify_ed25519(pubkey, canonical.as_bytes(), &sig) {
        ReceiptVerificationOutcome {
            ok: true,
            spec: Some(spec),
            verifier_key_id: Some(key_id),
            canonical_sha256: Some(digest),
            error: None,
        }
    } else {
        fail(
            Some(spec),
            Some(key_id),
            Some(digest),
            "signature verification failed".into(),
        )
    }
}

fn fail(
    spec: Option<String>,
    verifier_key_id: Option<String>,
    canonical_sha256: Option<String>,
    error: String,
) -> ReceiptVerificationOutcome {
    ReceiptVerificationOutcome {
        ok: false,
        spec,
        verifier_key_id,
        canonical_sha256,
        error: Some(error),
    }
}
