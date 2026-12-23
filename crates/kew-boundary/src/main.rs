//! `kew-boundary` CLI for verification, artifact extraction and lifecycle feeds.

use kew_boundary::audit_chain::{verify_chain, ChainRow};
use kew_boundary::crypto::{decode_hex_fixed, verify_ed25519};
use kew_boundary::extract_artifact::extract_workspace_artifact;
use kew_boundary::guard::{Decision, Options as GuardOptions};
use kew_boundary::model_eol::{self, Options as EolOptions};
use kew_boundary::receipt::{verify_receipt_bytes, ReceiptKind};
use kew_boundary::scan::scan_bytes;
use kew_boundary::timestamp::parse_rfc3339_micros;
use kew_boundary::tree_hash::compute_git_tree_sha256;
use std::io::{self, Read};
use std::path::PathBuf;
use std::process::ExitCode;

fn main() -> ExitCode {
    let Ok(args) = std::env::args_os()
        .skip(1)
        .map(|arg| arg.into_string())
        .collect::<Result<Vec<_>, _>>()
    else {
        eprintln!("kew-boundary: arguments must be valid UTF-8");
        return ExitCode::from(2);
    };
    match args.first().map(String::as_str) {
        Some("--version") | Some("-V") => {
            println!("kew-boundary {}", env!("CARGO_PKG_VERSION"));
            ExitCode::SUCCESS
        }
        Some("verify-ed25519") => cmd_verify_ed25519(&args[1..]),
        Some("verify-receipt") => cmd_verify_receipt(&args[1..]),
        Some("verify-audit-chain") => cmd_verify_audit_chain(&args[1..]),
        Some("scan-bytes") => cmd_scan_bytes(&args[1..]),
        Some("tree-hash") => cmd_tree_hash(&args[1..]),
        Some("extract-artifact") => cmd_extract_artifact(&args[1..]),
        Some("eval-eol-feed") => cmd_eval_eol_feed(&args[1..]),
        Some("guard") => cmd_guard(&args[1..]),
        _ => {
            eprintln!(
                "usage: kew-boundary <verify-ed25519|verify-receipt|verify-audit-chain|scan-bytes|tree-hash|extract-artifact|eval-eol-feed|guard|--version>"
            );
            ExitCode::from(2)
        }
    }
}

fn cmd_scan_bytes(args: &[String]) -> ExitCode {
    if args.is_empty() {
        if let Some(report) = read_stdin_all().ok().and_then(|input| scan_bytes(&input)) {
            if serde_json::to_writer(io::stdout().lock(), &report).is_ok() {
                return ExitCode::SUCCESS;
            }
        }
    }
    eprintln!("kew-boundary scan-bytes failed");
    ExitCode::from(2)
}

fn read_stdin_all() -> Result<Vec<u8>, String> {
    let mut buf = Vec::new();
    io::stdin()
        .read_to_end(&mut buf)
        .map_err(|e| format!("failed reading stdin: {e}"))?;
    Ok(buf)
}

fn guard_options(args: &[String]) -> Result<GuardOptions<'_>, String> {
    let mut options = GuardOptions::default();
    let mut seen = std::collections::HashSet::new();
    let mut args = args.iter();
    while let Some(flag) = args.next() {
        let value = args
            .next()
            .filter(|s| !s.is_empty() && !s.starts_with("--"))
            .ok_or_else(|| format!("missing value for {flag:?}"))?;
        match flag.as_str() {
            "--extra-prefix" => options.extra_prefix.push(value),
            "--extra-exact" => options.extra_exact.push(value),
            _ if !seen.insert(flag) => return Err(format!("duplicate argument {flag:?}")),
            "--allowed-branch-prefix" => options.allowed_branch_prefix = value,
            "--protected-base-branch" => options.protected_base_branch = value,
            _ => return Err(format!("unexpected argument {flag:?}")),
        }
    }
    Ok(options)
}

fn cmd_guard(args: &[String]) -> ExitCode {
    let options = match guard_options(args) {
        Ok(options) => options,
        Err(e) => {
            eprintln!("kew-boundary guard: {e}");
            return ExitCode::from(2);
        }
    };
    let decision = read_stdin_all().map_or(Decision::Invalid, |raw| options.inspect(&raw));
    let (reason, status) = match decision {
        Decision::Allow => return ExitCode::SUCCESS,
        Decision::Deny(reason) => (reason, ExitCode::SUCCESS),
        Decision::Invalid => (
            "tool_name missing or unparseable from the tool payload (failing closed).".into(),
            ExitCode::FAILURE,
        ),
    };
    let response = serde_json::json!({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": format!("BLOCKED by security hook: {reason}"),
        }
    });
    println!("{response}");
    status
}

fn eol_options(args: &[String]) -> Result<EolOptions, String> {
    let mut options = EolOptions::default();
    let mut seen = std::collections::HashSet::new();
    let mut args = args.iter();
    while let Some(flag) = args.next() {
        if !seen.insert(flag) {
            return Err(format!("duplicate argument {flag:?}"));
        }
        let mut value = || {
            args.next()
                .filter(|s| !s.is_empty() && !s.starts_with("--"))
                .ok_or_else(|| format!("missing value for {flag}"))
        };
        match flag.as_str() {
            "--via" => options.via = Some(value()?.clone()),
            "--days" => options.days = value()?.parse().map_err(|_| "invalid --days")?,
            "--now" => {
                options.now =
                    parse_rfc3339_micros(value()?).map_err(|e| format!("invalid --now: {e}"))?
            }
            "--allow-http-evidence" => options.allow_http_evidence = true,
            _ => return Err(format!("unexpected argument {flag:?}")),
        }
    }
    Ok(options)
}

fn cmd_eval_eol_feed(args: &[String]) -> ExitCode {
    let options = match eol_options(args) {
        Ok(options) => options,
        Err(e) => {
            eprintln!("kew-boundary eval-eol-feed: {e}");
            return ExitCode::from(2);
        }
    };
    let result = read_stdin_all().and_then(|bytes| {
        let json_str = std::str::from_utf8(&bytes).map_err(|e| format!("invalid UTF-8: {e}"))?;
        let rows = model_eol::evaluate_str(json_str, &options)?;
        serde_json::to_writer(io::stdout().lock(), &rows).map_err(|e| e.to_string())
    });
    match result {
        Ok(()) => {
            println!();
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("kew-boundary eval-eol-feed: {e}");
            ExitCode::FAILURE
        }
    }
}

fn cmd_verify_ed25519(args: &[String]) -> ExitCode {
    let mut pubkey_hex: Option<&str> = None;
    let mut sig_hex: Option<&str> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--pubkey-hex" if i + 1 < args.len() => {
                pubkey_hex = Some(&args[i + 1]);
                i += 2;
            }
            "--sig-hex" if i + 1 < args.len() => {
                sig_hex = Some(&args[i + 1]);
                i += 2;
            }
            other => {
                eprintln!("kew-boundary verify-ed25519: unexpected argument {other:?}");
                return ExitCode::from(2);
            }
        }
    }
    let (Some(pk_raw), Some(sig_raw)) = (pubkey_hex, sig_hex) else {
        eprintln!("kew-boundary verify-ed25519: requires --pubkey-hex and --sig-hex");
        return ExitCode::from(2);
    };
    let Ok(pk) = decode_hex_fixed::<32>(pk_raw) else {
        eprintln!("kew-boundary verify-ed25519: invalid --pubkey-hex");
        return ExitCode::from(2);
    };
    let Ok(sig) = decode_hex_fixed::<64>(sig_raw) else {
        eprintln!("kew-boundary verify-ed25519: invalid --sig-hex");
        return ExitCode::from(2);
    };
    let msg = match read_stdin_all() {
        Ok(b) => b,
        Err(e) => {
            eprintln!("kew-boundary verify-ed25519: {e}");
            return ExitCode::from(2);
        }
    };
    if verify_ed25519(&pk, &msg, &sig) {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_verify_receipt(args: &[String]) -> ExitCode {
    let mut kind: Option<ReceiptKind> = None;
    let mut pubkey_hex: Option<&str> = None;
    let mut key_id: Option<&str> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--kind" if i + 1 < args.len() => {
                kind = match args[i + 1].as_str() {
                    "proof" => Some(ReceiptKind::Proof),
                    "security" => Some(ReceiptKind::Security),
                    bad => {
                        eprintln!("kew-boundary verify-receipt: unknown --kind {bad:?}");
                        return ExitCode::from(2);
                    }
                };
                i += 2;
            }
            "--pubkey-hex" if i + 1 < args.len() => {
                pubkey_hex = Some(&args[i + 1]);
                i += 2;
            }
            "--key-id" if i + 1 < args.len() => {
                key_id = Some(&args[i + 1]);
                i += 2;
            }
            other => {
                eprintln!("kew-boundary verify-receipt: unexpected argument {other:?}");
                return ExitCode::from(2);
            }
        }
    }
    let (Some(receipt_kind), Some(pk_raw)) = (kind, pubkey_hex) else {
        eprintln!("kew-boundary verify-receipt: requires --kind and --pubkey-hex");
        return ExitCode::from(2);
    };
    let raw = match read_stdin_all() {
        Ok(b) => b,
        Err(e) => {
            eprintln!("kew-boundary verify-receipt: {e}");
            return ExitCode::from(2);
        }
    };
    let outcome = verify_receipt_bytes(receipt_kind, &raw, pk_raw, key_id);
    if let Ok(text) = serde_json::to_string(&outcome) {
        println!("{text}");
    }
    if outcome.ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_verify_audit_chain(args: &[String]) -> ExitCode {
    if !args.is_empty() {
        eprintln!("kew-boundary verify-audit-chain: takes no positional arguments");
        return ExitCode::from(2);
    }
    let raw = match read_stdin_all() {
        Ok(b) => b,
        Err(e) => {
            eprintln!("kew-boundary verify-audit-chain: {e}");
            return ExitCode::from(2);
        }
    };
    let rows: Vec<ChainRow> = match serde_json::from_slice(&raw) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("kew-boundary verify-audit-chain: invalid JSON rows: {e}");
            return ExitCode::from(2);
        }
    };
    let result = match verify_chain(&rows) {
        Ok(res) => res,
        Err(e) => {
            eprintln!("kew-boundary verify-audit-chain: {e}");
            return ExitCode::from(2);
        }
    };
    if let Ok(text) = serde_json::to_string(&result) {
        println!("{text}");
    }
    if result.ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_tree_hash(args: &[String]) -> ExitCode {
    let mut repo_dir = PathBuf::from(".");
    let mut commit = "HEAD".to_string();
    let mut excludes: Vec<String> = Vec::new();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--repo-dir" if i + 1 < args.len() => {
                repo_dir = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--commit" if i + 1 < args.len() => {
                commit = args[i + 1].clone();
                i += 2;
            }
            "--exclude" if i + 1 < args.len() => {
                excludes.push(args[i + 1].clone());
                i += 2;
            }
            other => {
                eprintln!("kew-boundary tree-hash: unexpected argument {other:?}");
                return ExitCode::from(2);
            }
        }
    }
    match compute_git_tree_sha256(&repo_dir, &commit, &excludes) {
        Ok(digest) => {
            println!("{digest}");
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("kew-boundary tree-hash: {e}");
            ExitCode::from(2)
        }
    }
}

fn cmd_extract_artifact(args: &[String]) -> ExitCode {
    if args.len() != 2 {
        eprintln!("usage: kew-boundary extract-artifact <base-commit> <output-dir>");
        return ExitCode::from(2);
    }
    let cwd = match std::env::current_dir() {
        Ok(dir) => dir,
        Err(e) => {
            eprintln!("extract: cannot determine current directory: {e}");
            return ExitCode::from(9);
        }
    };
    let output_dir = PathBuf::from(&args[1]);
    match extract_workspace_artifact(&cwd, &args[0], &output_dir) {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("{}", err.message);
            ExitCode::from(err.code)
        }
    }
}
