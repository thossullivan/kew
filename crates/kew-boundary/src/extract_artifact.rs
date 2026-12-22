//! In-container workspace artifact extractor matching `docker/extract-artifact.sh`
//! (element 6 of `docs/sandbox-entrypoint-contract.md`), without `jq`, `sha256sum`,
//! or `stat` subprocesses, and using `O_NOFOLLOW | O_NONBLOCK` on Unix.

use crate::crypto::encode_hex_lower;
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::process::Command;

#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

pub const WORKSPACE_SCOPE: &str = "workspace";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExtractError {
    pub code: u8,
    pub message: String,
}

impl ExtractError {
    fn new(code: u8, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

#[derive(Debug, Serialize)]
struct ManifestEntry {
    path: String,
    mode: String,
    sha256: String,
}

#[derive(Debug, Serialize)]
struct Manifest {
    scope: &'static str,
    base: String,
    entries: Vec<ManifestEntry>,
    deletions: Vec<String>,
}

struct StagingCleanup {
    path: PathBuf,
}

impl Drop for StagingCleanup {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

/// Extract the whole workspace diff relative to `base` into `output_dir`.
///
/// Mirrors the exact exit codes and manifest contract of `docker/extract-artifact.sh`:
/// - 3: `git` unavailable
/// - 4: `base` is not a commit in this checkout
/// - 5: missing git blob or base tree entry
/// - 6: unmerged path or unexpected diff status
/// - 7: `output_dir` already exists and is not empty
/// - 8: symlink or gitlink on either side (or symlink directory component)
/// - 9: not in a git tree, enumeration failed, or assume-unchanged/skip-worktree mark
/// - 10: non-regular file (e.g. FIFO) or unreadable file mode
/// - 11: `output_dir` lies inside the checkout being captured
pub fn extract_workspace_artifact(
    cwd: &Path,
    base: &str,
    output_dir: &Path,
) -> Result<(), ExtractError> {
    let out_abs = if output_dir.is_absolute() {
        output_dir.to_path_buf()
    } else {
        cwd.join(output_dir)
    };
    let out_norm = canonicalize_with_nonexistent_tail(&out_abs);

    let git_check = Command::new("git")
        .arg("--version")
        .output()
        .map_err(|_| ExtractError::new(3, "extract: git not found"))?;
    if !git_check.status.success() {
        return Err(ExtractError::new(3, "extract: git not found"));
    }

    let base_commit_spec = format!("{base}^{{commit}}");
    let verify = run_git(
        cwd,
        &["rev-parse", "--verify", "--quiet", &base_commit_spec],
    )?;
    if !verify.status.success() {
        return Err(ExtractError::new(
            4,
            format!("extract: base '{base}' is not a commit in this checkout"),
        ));
    }
    let resolved_base = String::from_utf8_lossy(&verify.stdout).trim().to_string();

    let toplevel_out = run_git(cwd, &["rev-parse", "--show-toplevel"])?;
    if !toplevel_out.status.success() {
        return Err(ExtractError::new(
            9,
            "extract: not inside a git working tree",
        ));
    }
    let toplevel_raw = String::from_utf8_lossy(&toplevel_out.stdout)
        .trim()
        .to_string();
    let toplevel = PathBuf::from(&toplevel_raw);
    let toplevel_norm = lexical_normalize(&toplevel);
    let toplevel_canon = fs::canonicalize(&toplevel).unwrap_or_else(|_| toplevel_norm.clone());

    if is_inside_checkout(&out_norm, &toplevel_norm)
        || is_inside_checkout(&out_norm, &toplevel_canon)
    {
        return Err(ExtractError::new(
            11,
            format!(
                "extract: output directory '{}' is inside the checkout it must capture",
                out_abs.display()
            ),
        ));
    }

    if out_abs.exists() {
        let mut dir_iter = fs::read_dir(&out_abs).map_err(|e| {
            ExtractError::new(7, format!("extract: cannot inspect output directory: {e}"))
        })?;
        if dir_iter.next().is_some() {
            return Err(ExtractError::new(
                7,
                "extract: output directory is not empty",
            ));
        }
    }

    let blobs_dir = out_abs.join("blobs");
    fs::create_dir_all(&blobs_dir).map_err(|e| {
        ExtractError::new(
            9,
            format!("extract: could not create output directory: {e}"),
        )
    })?;

    let staging = out_abs.join(".incoming");
    let _cleanup = StagingCleanup {
        path: staging.clone(),
    };

    let tracked_out = run_git(
        &toplevel,
        &[
            "diff",
            "--raw",
            "--abbrev=40",
            "--no-renames",
            "--ignore-submodules=none",
            "-z",
            base,
            "--",
        ],
    )?;
    if !tracked_out.status.success() {
        return Err(ExtractError::new(
            9,
            format!("extract: could not enumerate tracked changes against '{base}'"),
        ));
    }

    let staged_out = run_git(
        &toplevel,
        &[
            "diff",
            "--raw",
            "--abbrev=40",
            "--no-renames",
            "--ignore-submodules=none",
            "--cached",
            "-z",
            base,
            "--",
        ],
    )?;
    if !staged_out.status.success() {
        return Err(ExtractError::new(
            9,
            format!("extract: could not enumerate staged changes against '{base}'"),
        ));
    }

    let marks_out = run_git(&toplevel, &["ls-files", "-v", "-z"])?;
    if !marks_out.status.success() {
        return Err(ExtractError::new(
            9,
            "extract: could not enumerate the index",
        ));
    }

    let untracked_out = run_git(
        &toplevel,
        &["ls-files", "--others", "--exclude-standard", "-z"],
    )?;
    if !untracked_out.status.success() {
        return Err(ExtractError::new(
            9,
            "extract: could not enumerate untracked files",
        ));
    }

    let filemode = read_core_filemode(&toplevel);

    for record in split_nul(&marks_out.stdout) {
        reject_unusable_index_entry(record)?;
    }

    for (meta, path) in parse_raw_diff_pairs(&staged_out.stdout)? {
        reject_staged_shape(&meta, &path)?;
    }

    let mut entries_by_path: BTreeMap<String, ManifestEntry> = BTreeMap::new();
    let mut deletions_set: BTreeSet<String> = BTreeSet::new();

    for (meta, path) in parse_raw_diff_pairs(&tracked_out.stdout)? {
        handle_tracked(
            &toplevel,
            &blobs_dir,
            &staging,
            &meta,
            &path,
            &mut entries_by_path,
            &mut deletions_set,
        )?;
    }

    for raw_path in split_nul(&untracked_out.stdout) {
        let path = decode_git_path(raw_path)?;
        handle_untracked(
            &toplevel,
            &blobs_dir,
            &staging,
            &path,
            filemode,
            &mut entries_by_path,
        )?;
    }

    for entry_path in entries_by_path.keys() {
        deletions_set.remove(entry_path);
    }

    let manifest = Manifest {
        scope: WORKSPACE_SCOPE,
        base: resolved_base,
        entries: entries_by_path.into_values().collect(),
        deletions: deletions_set.into_iter().collect(),
    };

    let manifest_bytes = serde_json::to_vec_pretty(&manifest)
        .map_err(|e| ExtractError::new(9, format!("extract: manifest encode failed: {e}")))?;
    let mut manifest_file = File::create(out_abs.join("manifest.json"))
        .map_err(|e| ExtractError::new(9, format!("extract: manifest write failed: {e}")))?;
    manifest_file
        .write_all(&manifest_bytes)
        .and_then(|_| manifest_file.write_all(b"\n"))
        .map_err(|e| ExtractError::new(9, format!("extract: manifest write failed: {e}")))?;

    Ok(())
}

fn run_git(dir: &Path, args: &[&str]) -> Result<std::process::Output, ExtractError> {
    Command::new("git")
        .env("LC_ALL", "C")
        .current_dir(dir)
        .args(args)
        .output()
        .map_err(|_| ExtractError::new(3, "extract: git not found"))
}

fn read_core_filemode(toplevel: &Path) -> bool {
    match run_git(toplevel, &["config", "--get", "core.fileMode"]) {
        Ok(out) if out.status.success() => String::from_utf8_lossy(&out.stdout).trim() != "false",
        _ => true,
    }
}

fn lexical_normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

fn canonicalize_with_nonexistent_tail(path: &Path) -> PathBuf {
    let normalized = lexical_normalize(path);
    let mut existing = normalized.as_path();
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    while !existing.exists() {
        let Some(name) = existing.file_name() else {
            return normalized;
        };
        tail.push(name.to_os_string());
        match existing.parent() {
            Some(parent) => existing = parent,
            None => return normalized,
        }
    }
    let mut resolved = fs::canonicalize(existing).unwrap_or_else(|_| existing.to_path_buf());
    for part in tail.into_iter().rev() {
        resolved.push(part);
    }
    resolved
}

fn is_inside_checkout(out: &Path, toplevel: &Path) -> bool {
    out == toplevel || out.starts_with(toplevel)
}

fn split_nul(buf: &[u8]) -> impl Iterator<Item = &[u8]> {
    buf.split(|&b| b == 0).filter(|s| !s.is_empty())
}

fn decode_git_path(raw: &[u8]) -> Result<String, ExtractError> {
    std::str::from_utf8(raw)
        .map(str::to_string)
        .map_err(|_| ExtractError::new(9, "extract: non-UTF-8 path in git output"))
}

fn parse_raw_diff_pairs(buf: &[u8]) -> Result<Vec<(String, String)>, ExtractError> {
    let mut parts = split_nul(buf);
    let mut pairs = Vec::new();
    while let Some(meta_raw) = parts.next() {
        let Some(path_raw) = parts.next() else {
            return Err(ExtractError::new(
                9,
                "extract: malformed git diff --raw -z output",
            ));
        };
        let meta = decode_git_path(meta_raw)?;
        let path = decode_git_path(path_raw)?;
        pairs.push((meta, path));
    }
    Ok(pairs)
}

fn reject_unusable_index_entry(record: &[u8]) -> Result<(), ExtractError> {
    let Some(space_pos) = record.iter().position(|&b| b == b' ') else {
        return Ok(());
    };
    let tag = &record[..space_pos];
    let path = String::from_utf8_lossy(&record[space_pos + 1..]);
    if tag.len() == 1 {
        let b = tag[0];
        if b.is_ascii_lowercase() || b == b'S' {
            return Err(ExtractError::new(
                9,
                format!(
                    "extract: refusing '{path}': its index entry is marked '{}', so changes to it cannot be enumerated",
                    b as char
                ),
            ));
        }
        if b == b'M' {
            return Err(ExtractError::new(
                6,
                format!("extract: refusing '{path}': the path is unmerged"),
            ));
        }
    }
    Ok(())
}

fn refuse_link(path: &str, mode: &str) -> ExtractError {
    ExtractError::new(
        8,
        format!(
            "extract: refusing '{path}' (mode {mode}): symlinks and gitlinks cannot be carried"
        ),
    )
}

fn reject_uncarryable_mode(path: &str, mode: &str) -> Result<(), ExtractError> {
    match mode {
        "120000" | "160000" => Err(refuse_link(path, mode)),
        _ => Ok(()),
    }
}

fn parse_meta_fields(meta: &str) -> Result<(&str, &str, &str, &str), ExtractError> {
    let stripped = meta.strip_prefix(':').unwrap_or(meta);
    let mut iter = stripped.split(' ');
    let srcmode = iter
        .next()
        .ok_or_else(|| ExtractError::new(9, "extract: missing srcmode"))?;
    let dstmode = iter
        .next()
        .ok_or_else(|| ExtractError::new(9, "extract: missing dstmode"))?;
    let _srcoid = iter
        .next()
        .ok_or_else(|| ExtractError::new(9, "extract: missing srcoid"))?;
    let dstoid = iter
        .next()
        .ok_or_else(|| ExtractError::new(9, "extract: missing dstoid"))?;
    let status = iter
        .next()
        .ok_or_else(|| ExtractError::new(9, "extract: missing status"))?;
    Ok((srcmode, dstmode, dstoid, status))
}

fn reject_staged_shape(meta: &str, path: &str) -> Result<(), ExtractError> {
    let (srcmode, dstmode, _, _) = parse_meta_fields(meta)?;
    reject_uncarryable_mode(path, srcmode)?;
    reject_uncarryable_mode(path, dstmode)?;
    Ok(())
}

fn reject_link_components(toplevel: &Path, rel_path: &str) -> Result<(), ExtractError> {
    let mut walked = toplevel.to_path_buf();
    let mut rel_walked = String::new();
    for component in rel_path.split('/') {
        if component.is_empty() {
            continue;
        }
        walked.push(component);
        if !rel_walked.is_empty() {
            rel_walked.push('/');
        }
        rel_walked.push_str(component);
        match fs::symlink_metadata(&walked) {
            Ok(meta) if meta.file_type().is_symlink() => {
                return Err(refuse_link(&rel_walked, "120000"));
            }
            Ok(_) => {}
            Err(e) => {
                return Err(ExtractError::new(
                    10,
                    format!(
                        "extract: refusing '{rel_path}': cannot stat component '{rel_walked}': {e}"
                    ),
                ));
            }
        }
    }
    Ok(())
}

fn open_regular_nofollow(
    toplevel: &Path,
    rel_path: &str,
) -> Result<(File, fs::Metadata), ExtractError> {
    reject_link_components(toplevel, rel_path)?;
    let full = toplevel.join(rel_path);
    let pre_meta = fs::symlink_metadata(&full).map_err(|_| {
        ExtractError::new(
            10,
            format!(
                "extract: refusing '{rel_path}': not a regular file that publication can carry"
            ),
        )
    })?;
    if pre_meta.file_type().is_symlink() {
        return Err(refuse_link(rel_path, "120000"));
    }
    if !pre_meta.file_type().is_file() {
        return Err(ExtractError::new(
            10,
            format!(
                "extract: refusing '{rel_path}': not a regular file that publication can carry"
            ),
        ));
    }

    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    opts.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);

    let file = opts.open(&full).map_err(|e| {
        #[cfg(unix)]
        if e.raw_os_error() == Some(libc::ELOOP) {
            return refuse_link(rel_path, "120000");
        }
        ExtractError::new(
            10,
            format!("extract: refusing '{rel_path}': cannot open regular file ({e})"),
        )
    })?;

    let fd_meta = file.metadata().map_err(|e| {
        ExtractError::new(
            10,
            format!("extract: refusing '{rel_path}': its mode could not be read ({e})"),
        )
    })?;
    if !fd_meta.file_type().is_file() {
        return Err(ExtractError::new(
            10,
            format!(
                "extract: refusing '{rel_path}': not a regular file that publication can carry"
            ),
        ));
    }
    Ok((file, fd_meta))
}

fn stage_reader_to_blob<R: Read>(
    reader: &mut R,
    staging: &Path,
    blobs_dir: &Path,
) -> Result<String, ExtractError> {
    let mut dst = File::create(staging)
        .map_err(|e| ExtractError::new(9, format!("extract: cannot create staging blob: {e}")))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = reader
            .read(&mut buf)
            .map_err(|e| ExtractError::new(9, format!("extract: failed reading blob: {e}")))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
        dst.write_all(&buf[..n])
            .map_err(|e| ExtractError::new(9, format!("extract: failed writing blob: {e}")))?;
    }
    dst.flush()
        .map_err(|e| ExtractError::new(9, format!("extract: failed flushing blob: {e}")))?;
    drop(dst);

    let digest = encode_hex_lower(&hasher.finalize());
    let target = blobs_dir.join(&digest);
    if target.exists() {
        let _ = fs::remove_file(staging);
    } else {
        fs::rename(staging, &target).map_err(|e| {
            ExtractError::new(9, format!("extract: failed moving blob into place: {e}"))
        })?;
    }
    Ok(digest)
}

fn carry_worktree_file(
    toplevel: &Path,
    blobs_dir: &Path,
    staging: &Path,
    path: &str,
    mode: &str,
    entries_by_path: &mut BTreeMap<String, ManifestEntry>,
) -> Result<(), ExtractError> {
    let (mut file, _) = open_regular_nofollow(toplevel, path)?;
    let sha256 = stage_reader_to_blob(&mut file, staging, blobs_dir)?;
    entries_by_path.insert(
        path.to_string(),
        ManifestEntry {
            path: path.to_string(),
            mode: mode.to_string(),
            sha256,
        },
    );
    Ok(())
}

fn carry_git_object(
    toplevel: &Path,
    blobs_dir: &Path,
    staging: &Path,
    path: &str,
    mode: &str,
    oid: &str,
    entries_by_path: &mut BTreeMap<String, ManifestEntry>,
) -> Result<(), ExtractError> {
    let out = run_git(toplevel, &["cat-file", "blob", oid])?;
    if !out.status.success() {
        return Err(ExtractError::new(
            5,
            format!("extract: no tree entry for {path}"),
        ));
    }
    let mut cursor = io::Cursor::new(&out.stdout);
    let sha256 = stage_reader_to_blob(&mut cursor, staging, blobs_dir)?;
    entries_by_path.insert(
        path.to_string(),
        ManifestEntry {
            path: path.to_string(),
            mode: mode.to_string(),
            sha256,
        },
    );
    Ok(())
}

fn handle_tracked(
    toplevel: &Path,
    blobs_dir: &Path,
    staging: &Path,
    meta: &str,
    path: &str,
    entries_by_path: &mut BTreeMap<String, ManifestEntry>,
    deletions_set: &mut BTreeSet<String>,
) -> Result<(), ExtractError> {
    let (srcmode, dstmode, dstoid, status) = parse_meta_fields(meta)?;
    reject_uncarryable_mode(path, srcmode)?;
    reject_uncarryable_mode(path, dstmode)?;

    match status {
        "D" => {
            if srcmode == "000000" {
                return Err(ExtractError::new(
                    5,
                    format!("extract: no tree entry for {path}"),
                ));
            }
            deletions_set.insert(path.to_string());
            Ok(())
        }
        "A" | "M" | "T" => {
            if dstmode != "100644" && dstmode != "100755" {
                return Err(refuse_link(path, dstmode));
            }
            if dstoid.bytes().any(|b| b != b'0') {
                carry_git_object(
                    toplevel,
                    blobs_dir,
                    staging,
                    path,
                    dstmode,
                    dstoid,
                    entries_by_path,
                )
            } else {
                carry_worktree_file(toplevel, blobs_dir, staging, path, dstmode, entries_by_path)
            }
        }
        "U" => Err(ExtractError::new(
            6,
            format!("extract: refusing '{path}': the path is unmerged"),
        )),
        other => Err(ExtractError::new(
            6,
            format!("extract: unexpected status '{other}' for {path}"),
        )),
    }
}

fn handle_untracked(
    toplevel: &Path,
    blobs_dir: &Path,
    staging: &Path,
    path: &str,
    filemode: bool,
    entries_by_path: &mut BTreeMap<String, ManifestEntry>,
) -> Result<(), ExtractError> {
    let (mut file, meta) = open_regular_nofollow(toplevel, path)?;
    #[cfg(unix)]
    let is_exec = filemode && (meta.permissions().mode() & 0o100 != 0);
    #[cfg(not(unix))]
    let is_exec = {
        let _ = (filemode, &meta);
        false
    };
    let mode = if is_exec { "100755" } else { "100644" };
    let sha256 = stage_reader_to_blob(&mut file, staging, blobs_dir)?;
    entries_by_path.insert(
        path.to_string(),
        ManifestEntry {
            path: path.to_string(),
            mode: mode.to_string(),
            sha256,
        },
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lexical_normalize_detects_output_inside_checkout() {
        let root = Path::new("/tmp/work/repo");
        assert!(is_inside_checkout(
            &lexical_normalize(Path::new("/tmp/work/repo/sub/../artifact")),
            root
        ));
        assert!(!is_inside_checkout(
            &lexical_normalize(Path::new("/tmp/work/repo-artifact")),
            root
        ));
    }

    #[test]
    fn unusable_index_tags_refuse_with_expected_exit_codes() {
        assert_eq!(reject_unusable_index_entry(b"h a.txt").unwrap_err().code, 9);
        assert_eq!(reject_unusable_index_entry(b"S a.txt").unwrap_err().code, 9);
        assert_eq!(reject_unusable_index_entry(b"M a.txt").unwrap_err().code, 6);
        assert!(reject_unusable_index_entry(b"H a.txt").is_ok());
    }
}
