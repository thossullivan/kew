//! Cycle-free SHA-256 over `git ls-tree -r --full-tree -z <commit>` matching
//! `kew.security_gate.compute_git_tree_sha256`.

use crate::crypto::encode_hex_lower;
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::path::Path;
use std::process::Command;

fn normalize_rel_path(path: &str) -> String {
    let mut cleaned = path.trim();
    while let Some(stripped) = cleaned.strip_prefix("./") {
        cleaned = stripped;
    }
    cleaned.trim_end_matches('/').to_string()
}

/// Compute the deterministic git tree SHA-256 over a repository commit.
pub fn compute_git_tree_sha256(
    repo_dir: &Path,
    commit: &str,
    exclude_paths: &[String],
) -> Result<String, String> {
    let root = repo_dir
        .canonicalize()
        .map_err(|e| format!("cannot resolve repo_dir {}: {e}", repo_dir.display()))?;
    let output = Command::new("git")
        .arg("--no-replace-objects")
        .arg("-C")
        .arg(&root)
        .args(["ls-tree", "-r", "--full-tree", "-z", commit])
        .output()
        .map_err(|e| format!("failed to spawn git: {e}"))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!(
            "git ls-tree failed for {} ({commit}): {}",
            root.display(),
            stderr.trim()
        ));
    }

    hash_ls_tree_bytes(&output.stdout, exclude_paths)
}

/// Hash raw `git ls-tree -r --full-tree -z` bytes identically to Python.
pub fn hash_ls_tree_bytes(stdout: &[u8], exclude_paths: &[String]) -> Result<String, String> {
    let excluded: HashSet<String> = exclude_paths
        .iter()
        .filter(|p| !p.trim().is_empty())
        .map(|p| normalize_rel_path(p))
        .collect();

    let mut entries: Vec<(String, Vec<u8>)> = Vec::new();
    for raw_record in stdout.split(|&b| b == 0) {
        if raw_record.is_empty() {
            continue;
        }
        let Some(tab_pos) = raw_record.iter().position(|&b| b == b'\t') else {
            return Err("malformed git ls-tree record: missing tab separator".into());
        };
        let raw_path = &raw_record[tab_pos + 1..];
        let rel_path = normalize_rel_path(&String::from_utf8_lossy(raw_path));
        if excluded.contains(&rel_path) {
            continue;
        }
        entries.push((rel_path, raw_record.to_vec()));
    }

    entries.sort_by(|a, b| a.0.cmp(&b.0));

    let mut hasher = Sha256::new();
    for (_, record) in entries {
        hasher.update(&record);
        hasher.update([0u8]);
    }
    Ok(encode_hex_lower(&hasher.finalize()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn excludes_normalized_paths_and_sorts_deterministically() {
        let input = b"100644 blob aaaa\tb.txt\x00100644 blob bbbb\ta.txt\x00100644 blob cccc\t.kew/security-receipt.json\x00";
        let h1 = hash_ls_tree_bytes(input, &[".kew/security-receipt.json".into()]).unwrap();
        let reordered = b"100644 blob bbbb\ta.txt\x00100644 blob aaaa\tb.txt\x00";
        let h2 = hash_ls_tree_bytes(reordered, &[]).unwrap();
        assert_eq!(h1, h2);
        assert_eq!(h1.len(), 64);
    }
}
