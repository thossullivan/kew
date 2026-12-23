//! PreToolUse denylist. Match the template's whitespace words, even in quoted
//! text and comments. Never expand or execute the supplied shell command.

use serde_json::Value;
use std::env;
use std::fs;
use std::io::ErrorKind;
use std::path::{Component, Path, PathBuf};
use std::process::Command;

const PREFIX: &[&str] = &[
    "git push --force",
    "git push -f",
    "git push origin +main",
    "git push origin +master",
    "git branch -D main",
    "git branch -D master",
    "git branch -d main",
    "git branch -d master",
    "git checkout --orphan",
    "git reset --hard",
    "git clean -fd",
    "sudo ",
    "chmod 777",
    "eval ",
    "base64 -d",
    "base64 --decode",
    "printenv",
    "echo $ANTHROPIC",
    "echo $GITHUB_TOKEN",
    "echo $GH_TOKEN",
    "sh -c ",
    "bash -c ",
];
const EXACT: &[&str] = &["rm -rf /", "rm -rf /*", "rm -rf .", "> /dev/sda", "env"];

pub struct Options<'a> {
    pub extra_prefix: Vec<&'a str>,
    pub extra_exact: Vec<&'a str>,
    pub allowed_branch_prefix: &'a str,
    pub protected_base_branch: &'a str,
}

impl Default for Options<'_> {
    fn default() -> Self {
        Self {
            extra_prefix: Vec::new(),
            extra_exact: Vec::new(),
            allowed_branch_prefix: "agent/issue-",
            protected_base_branch: "main",
        }
    }
}

pub enum Decision {
    Allow,
    Deny(String),
    Invalid,
}

fn assigned_worktree() -> Option<PathBuf> {
    env::var_os("AGENT_ASSIGNED_WORKTREE")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
}

// Bash command substitution drops NULs, then removes trailing newlines.
fn shell_text(value: &Value) -> String {
    let mut text = value.as_str().unwrap_or_default().replace('\0', "");
    text.truncate(text.trim_end_matches('\n').len());
    text
}

impl Options<'_> {
    pub fn inspect(&self, input: &[u8]) -> Decision {
        let Ok(payload) = serde_json::from_slice::<Value>(input) else {
            return Decision::Invalid;
        };
        let input = &payload["tool_input"];
        match shell_text(&payload["tool_name"]).as_str() {
            "" => Decision::Invalid,
            "Bash" => self
                .bash(&shell_text(&input["command"]))
                .map_or(Decision::Allow, Decision::Deny),
            "Write" | "Edit" if assigned_worktree().is_some() => {
                let path = shell_text(&input["file_path"]);
                if !path.is_empty() && protected_path(Path::new(&path)) {
                    Decision::Deny(
                        "writes to .claude/ are not allowed (protects hooks and settings).".into(),
                    )
                } else {
                    Decision::Allow
                }
            }
            _ => Decision::Allow,
        }
    }

    fn bash(&self, command: &str) -> Option<String> {
        if ["| bash", "| sh", "| zsh"]
            .iter()
            .any(|s| command.contains(s))
        {
            return Some("pipe-to-shell is not permitted.".into());
        }
        if full_command_upload(command) {
            return Some(
                "file upload via curl/wget is not permitted (data exfiltration risk).".into(),
            );
        }

        let mut dirs = Directories {
            cwd: env::current_dir().ok(),
            proc_env: false,
        };
        for (segment, piped) in command.split('\n').flat_map(segments) {
            if let Some(reason) = self.check_segment(segment, piped, &dirs) {
                return Some(format!("'{reason}' is a destructive operation."));
            }
            dirs.track_cd(segment);
        }
        None
    }

    fn check_segment(&self, segment: &str, piped: bool, dirs: &Directories) -> Option<String> {
        if segment.contains("<(") || segment.contains(">(") {
            return Some("process substitution".into());
        }
        if segment.contains("$(") || segment.contains('`') {
            return Some("subshell".into());
        }

        let normalized = normalize(segment);
        let Some(cmd) = peel(&normalized, piped) else {
            return Some("env".into());
        };
        if cmd.name == "git" && force_push(cmd.rest) {
            return Some("git push --force".into());
        }
        if matches!(cmd.name, "curl" | "wget") && upload(cmd.name, cmd.rest) {
            return Some("file upload via curl/wget".into());
        }
        if piped && executes_stdin(cmd.name, cmd.rest) {
            return Some("interpreter stdin execution".into());
        }
        if cmd.reads_proc(dirs.proc_env) {
            return Some("/proc environment read".into());
        }
        if let Some(reason) = cmd.write_reason(&normalized) {
            return Some(reason.into());
        }
        if let Some(rest) = normalized.strip_prefix("git ") {
            if let Some(reason) = self.ref_mutation(rest, dirs.cwd.as_deref()) {
                return Some(reason);
            }
        }

        let forms = [normalized.as_str(), cmd.text.as_str()];
        let prefix = PREFIX
            .iter()
            .chain(&self.extra_prefix)
            .find(|&&p| forms.iter().any(|s| s.starts_with(p)));
        prefix
            .or_else(|| {
                EXACT.iter().chain(&self.extra_exact).find(|&&p| {
                    forms.iter().any(|s| {
                        s.strip_prefix(p)
                            .is_some_and(|tail| tail.is_empty() || tail.starts_with(' '))
                    })
                })
            })
            .map(|p| p.to_string())
    }
}

// Walk links before consuming "..". A link can point to another link or to
// a directory that does not exist yet, so canonicalize() alone cannot do this.
fn resolve_missing(path: &Path, resolved: &mut PathBuf, links: &mut u32) -> Option<()> {
    for component in path.components() {
        match component {
            Component::ParentDir => {
                resolved.pop();
            }
            Component::CurDir => {}
            Component::Normal(name) => {
                resolved.push(name);
                match fs::read_link(&resolved) {
                    Ok(target) => {
                        *links = links.checked_sub(1)?;
                        resolved.pop();
                        resolve_missing(&target, resolved, links)?;
                    }
                    Err(e)
                        if matches!(
                            e.kind(),
                            ErrorKind::InvalidInput
                                | ErrorKind::NotFound
                                | ErrorKind::NotADirectory
                        ) => {}
                    Err(_) => return None,
                }
            }
            _ => resolved.push(component),
        }
    }
    Some(())
}

fn protected_path(path: &Path) -> bool {
    let mut resolved = PathBuf::new();
    let Ok(absolute) = std::path::absolute(path) else {
        return true;
    };
    resolve_missing(&absolute, &mut resolved, &mut 40).is_none()
        || resolved
            .components()
            .any(|part| part.as_os_str() == ".claude")
}

fn space(c: char) -> bool {
    c.is_ascii_whitespace() || c == '\x0b'
}

fn normalize(segment: &str) -> String {
    let mut text = String::with_capacity(segment.len());
    for c in segment.chars() {
        if !space(c) {
            text.push(c);
        } else if !text.ends_with(' ') {
            text.push(' ');
        }
    }
    text
}

fn operator(line: &[u8], i: usize) -> usize {
    let prev = i.checked_sub(1).map(|n| line[n]);
    let next = line.get(i + 1);
    match line[i] {
        b'&' if next == Some(&b'&') => 2,
        b'|' if next == Some(&b'&') => 2,
        b'|' if prev != Some(b'>') => {
            if next == Some(&b'|') {
                2
            } else {
                1
            }
        }
        b';' => 1,
        b'&' if !matches!(prev, Some(b'>' | b'&' | b'|')) && !matches!(next, Some(b'&' | b'>')) => {
            1
        }
        _ => 0,
    }
}

fn segments(line: &str) -> impl Iterator<Item = (&str, bool)> {
    let mut start = 0;
    let mut piped = false;
    std::iter::from_fn(move || {
        while start < line.len() {
            let from = start;
            let was_piped = piped;
            let Some((i, width)) = (start..line.len()).find_map(|i| {
                let width = operator(line.as_bytes(), i);
                (width > 0).then_some((i, width))
            }) else {
                start = line.len();
                let tail = line[from..].trim_start_matches(space);
                return (!tail.is_empty()).then_some((tail, was_piped));
            };
            start = i + width;
            piped = matches!(&line[i..start], "|" | "|&");
            let segment = line[from..i].trim_matches(space);
            if !segment.is_empty() {
                return Some((segment, was_piped));
            }
        }
        None
    })
}

fn unquote(s: &str) -> &str {
    for quote in ['"', '\''] {
        if let Some(inner) = s.strip_prefix(quote).and_then(|s| s.strip_suffix(quote)) {
            return inner;
        }
    }
    s
}

fn word(s: &str) -> (&str, &str) {
    s.split_once(' ').unwrap_or((s, ""))
}

fn skip_word(s: &str) -> &str {
    s.split_once(' ').map_or(s, |(_, rest)| rest)
}

fn without_fd(s: &str) -> &str {
    s.strip_prefix(|c: char| c.is_ascii_digit()).unwrap_or(s)
}

struct Peeled<'a> {
    name: &'a str,
    rest: &'a str,
    text: String,
    redirects: Vec<&'a str>,
}

/// Return None for an environment dump. Only peel the wrappers the shell
/// guard models. Leading redirects participate in the proc scan only.
fn peel(mut text: &str, piped: bool) -> Option<Peeled<'_>> {
    let mut redirects = Vec::new();
    loop {
        text = text.trim_start_matches(' ');
        if let Some(group) = text.strip_prefix("( ") {
            let group = group.strip_suffix(" )").unwrap_or(group);
            text = group.strip_suffix(')').unwrap_or(group);
        } else if let Some(inner) = text.strip_prefix("{ ").or_else(|| text.strip_prefix('\\')) {
            text = inner;
        }
        let (mut head, mut rest) = word(text);
        let op = without_fd(head);
        if op.starts_with(['<', '>']) || head.starts_with("&>") {
            if op.starts_with('<') && !op.starts_with("<<") && op.len() > 1 {
                let (input, file) = head.split_at(head.len() - op.len() + 1);
                if !rest.is_empty() {
                    redirects.extend([input, file]);
                    text = rest;
                    continue;
                }
                head = input;
                rest = file;
            } else if matches!(op, "<" | ">" | ">>" | "<<")
                || matches!(head, ">|" | "&>" | "&>>" | "<<<")
            {
                if let Some((file, tail)) = rest.split_once(' ') {
                    redirects.extend([head, file]);
                    text = tail;
                    continue;
                }
            } else if !rest.is_empty() {
                redirects.push(head);
                text = rest;
                continue;
            }
        }

        let name = unquote(head).rsplit('/').next().unwrap();
        text = match name {
            "command" | "builtin" | "exec" | "nohup" | "time" => rest,
            "timeout" => skip_word(rest),
            "nice" if rest.starts_with("-n ") => skip_word(&rest[3..]),
            "nice"
                if rest
                    .strip_prefix('-')
                    .is_some_and(|s| s.starts_with(|c: char| c.is_ascii_digit())) =>
            {
                skip_word(rest)
            }
            "nice" => rest,
            "xargs" if piped => rest,
            "env" => {
                loop {
                    let (arg, tail) = word(rest);
                    if !arg.starts_with('-') && !arg.contains('=') {
                        break;
                    }
                    rest = tail;
                }
                if rest.is_empty() {
                    return None;
                }
                rest
            }
            _ => {
                let mut command = if name == "xargs" { head } else { name }.to_owned();
                if !rest.is_empty() || text.ends_with(' ') {
                    command.push(' ');
                    command.push_str(rest);
                }
                return Some(Peeled {
                    name,
                    rest,
                    text: command,
                    redirects,
                });
            }
        };
    }
}

fn short_flag(token: &str, flag: char) -> bool {
    token
        .strip_prefix('-')
        .is_some_and(|s| !s.starts_with('-') && s.contains(flag))
}

fn force_push(mut args: &str) -> bool {
    loop {
        let (flag, rest) = word(args);
        args = match flag {
            "-c" | "-C" | "--git-dir" | "--work-tree" => skip_word(rest),
            "--no-pager" | "-p" => rest,
            s if s.starts_with("--git-dir=") || s.starts_with("--work-tree=") => rest,
            "push" => {
                return rest.split(' ').map(unquote).any(|s| {
                    matches!(s, "--force" | "--force-with-lease" | "--force-if-includes")
                        || s.starts_with("--force-with-lease=")
                        || s.starts_with('+')
                        || short_flag(s, 'f')
                })
            }
            _ => return false,
        };
    }
}

fn full_command_upload(command: &str) -> bool {
    if command
        .split_once("wget ")
        .is_some_and(|(_, tail)| tail.contains("--post-file"))
    {
        return true;
    }
    let Some((_, tail)) = command.split_once("curl ") else {
        return false;
    };
    [
        "-d @",
        "--data @",
        "--data-binary @",
        "--data-raw @",
        "--upload-file ",
    ]
    .iter()
    .any(|s| tail.contains(s))
        || ["-F ", "--form "]
            .iter()
            .any(|s| tail.split_once(s).is_some_and(|(_, arg)| arg.contains('@')))
}

fn upload(name: &str, rest: &str) -> bool {
    let mut previous = "";
    for token in rest.split(' ').map(unquote) {
        if name == "wget" {
            if matches!(token.split('=').next(), Some("--post-file" | "--body-file")) {
                return true;
            }
            continue;
        }
        let file = token
            .split_once('@')
            .is_some_and(|(_, tail)| !tail.is_empty());
        if short_flag(token, 'T') || token == "--upload-file" || token.starts_with("--upload-file=")
        {
            return true;
        }
        if file
            && (matches!(previous, "-F" | "--form")
                || (token.starts_with('@')
                    && (matches!(previous, "-d" | "--json") || previous.starts_with("--data")))
                || token.starts_with("-F")
                || token.starts_with("--form=")
                || token.starts_with("--data")
                || token.starts_with("-d@"))
        {
            return true;
        }
        previous = token;
    }
    false
}

fn inline_program(name: &str, token: &str) -> bool {
    let Some(switches) = token.strip_prefix('-') else {
        return false;
    };
    let suffix = switches.trim_start_matches(|c: char| "lnpaws".contains(c) || c.is_ascii_digit());
    suffix.starts_with('e') || (name == "perl" && suffix.starts_with('E'))
}

fn executes_stdin(name: &str, rest: &str) -> bool {
    let kind = match name {
        "bash" | "sh" | "zsh" | "dash" | "ksh" => "shell",
        "python" | "python3" => "python",
        s if s.starts_with("python3.") || s.starts_with("python2") || s.starts_with("pypy") => {
            "python"
        }
        "perl" | "ruby" | "node" => name,
        _ => return false,
    };
    let mut program = false;
    let mut tokens = rest.split(' ');
    while let Some(raw) = tokens.next() {
        let token = unquote(raw);
        if token == raw && token.contains(['"', '\'']) {
            if token.starts_with('-') {
                return true;
            }
            continue;
        }
        match (kind, token) {
            (_, "-" | "/dev/stdin" | "/dev/fd/0" | "/proc/self/fd/0")
            | ("shell", "-s" | "--init-file") => return true,
            ("shell", "-c")
            | ("python", "-c" | "-m")
            | ("node", "-e" | "--eval" | "-p" | "--print" | "--check" | "-c") => program = true,
            ("ruby" | "perl", s) if inline_program(kind, s) => program = true,
            (
                "node",
                "--env-file"
                | "-r"
                | "--require"
                | "--loader"
                | "--experimental-loader"
                | "--import"
                | "-C",
            )
            | ("ruby", "-C" | "-E" | "-I" | "-r")
            | ("perl", "-I" | "-M")
            | ("python", "-W" | "-X")
            | ("shell", "-o") => {
                tokens.next();
            }
            (_, s) if !s.starts_with(['-', '+']) && s.contains(['/', '.']) => program = true,
            _ => {}
        }
    }
    !program
}

fn proc_suffix(path: &str) -> Option<&str> {
    let rest = path.strip_prefix("/proc/")?;
    let (pid, suffix) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
    (matches!(pid, "self" | "thread-self")
        || (!pid.is_empty() && pid.bytes().all(|c| c.is_ascii_digit())))
    .then_some(suffix)
}

impl Peeled<'_> {
    fn reads_proc(&self, proc_env: bool) -> bool {
        let reader = matches!(
            self.name,
            "cat"
                | "less"
                | "more"
                | "head"
                | "tail"
                | "xxd"
                | "strings"
                | "cp"
                | "dd"
                | "od"
                | "grep"
                | "base64"
                | "tr"
        );
        let mut pattern_seen = self.name != "grep";
        let mut redirected = false;
        let first = without_fd(self.name).starts_with('<').then_some(self.name);
        for raw in first
            .into_iter()
            .chain(self.rest.split(' ').filter(|s| !s.is_empty()))
            .chain(self.redirects.iter().copied())
        {
            let mut token = unquote(raw);
            if without_fd(token).starts_with('<') {
                token = without_fd(token);
            }
            if token == "<" {
                redirected = true;
                continue;
            }
            let input = token
                .strip_prefix('<')
                .or_else(|| token.strip_prefix("if="));
            let path = input.unwrap_or(token);
            if (redirected || input.is_some() || (reader && pattern_seen))
                && (proc_suffix(path) == Some("/environ") || (proc_env && path == "environ"))
            {
                return true;
            }
            pattern_seen |= !token.starts_with('-');
            redirected = false;
        }
        false
    }

    fn write_reason(&self, normalized: &str) -> Option<&'static str> {
        if let Some((_, tail)) = normalized.split_once('>') {
            if tail.contains(".claude") {
                return Some(".claude write (redirect)");
            }
            if tail.contains('$') {
                return Some(".claude write (dynamic redirect target)");
            }
        }
        if (matches!(
            self.name,
            "cp" | "mv" | "tee" | "install" | "dd" | "rsync" | "ln"
        ) && self.text.contains(' '))
            || self.text.starts_with("sed -i")
        {
            if normalized.contains(".claude") {
                return Some(".claude write (copy/move/tee)");
            }
            if normalized.contains('$') {
                return Some(".claude write (dynamic target)");
            }
        }
        None
    }
}

struct Directories {
    cwd: Option<PathBuf>,
    proc_env: bool,
}

fn cd_target(mut args: &str) -> Option<&str> {
    while args.starts_with('-') {
        let (flag, rest) = args.split_once(' ')?;
        if flag == "--" {
            return Some(rest);
        }
        if !flag[1..].chars().all(|c| "LPe@".contains(c)) {
            return None;
        }
        args = rest;
    }
    (!args.is_empty()).then_some(args)
}

fn resolve_directory(target: &str, base: Option<&Path>) -> Option<PathBuf> {
    let target = unquote(target);
    let path = Path::new(target.strip_prefix("-- ").map(unquote).unwrap_or(target));
    let path = if path.is_absolute() {
        path.to_owned()
    } else {
        base?.join(path)
    };
    // The template uses logical cd followed by physical pwd. Validate each
    // directory before collapsing "..", then resolve the remaining symlinks.
    let mut logical = PathBuf::new();
    for part in path.components() {
        if part == Component::ParentDir {
            if !logical.is_dir() {
                return None;
            }
            logical.pop();
        } else {
            logical.push(part);
        }
    }
    let dir = logical.canonicalize().ok()?;
    dir.is_dir().then_some(dir)
}

impl Directories {
    fn track_cd(&mut self, segment: &str) {
        let segment = segment.trim_start_matches(|c| c == '(' || space(c));
        if segment == "cd" {
            self.cwd = None;
            return;
        }
        let Some(args) = segment.strip_prefix("cd ") else {
            return;
        };
        let target = cd_target(args);
        self.cwd = target.and_then(|path| resolve_directory(path, self.cwd.as_deref()));
        self.proc_env = target.and_then(|s| proc_suffix(unquote(s))).is_some()
            || self
                .cwd
                .as_deref()
                .and_then(Path::to_str)
                .and_then(proc_suffix)
                .is_some();
    }
}

fn git_path(args: &str) -> (&str, &str) {
    if let Some(quote @ ('"' | '\'')) = args.chars().next() {
        if let Some((path, rest)) = args[1..].split_once(quote) {
            return (path, rest.strip_prefix(' ').unwrap_or(rest));
        }
        return (&args[1..], args);
    }
    word(args)
}

// Only these two fixed, read-only queries run. Never pass hook arguments to Git.
fn git_query(dir: &Path, args: &[&str]) -> Option<String> {
    let output = Command::new("git")
        .current_dir(dir)
        .args(args)
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let text = String::from_utf8(output.stdout).ok()?;
    let value = text.trim_end_matches('\n');
    (!value.is_empty()).then(|| value.to_owned())
}

const RETARGET: &[&str] = &[
    "checkout -B ",
    "update-ref ",
    "branch -f ",
    "branch --force ",
];

impl Options<'_> {
    fn ref_mutation(&self, mut args: &str, cwd: Option<&Path>) -> Option<String> {
        let mut dir = cwd.map(Path::to_owned);
        let has_path = args.starts_with("-C ");
        while let Some(tail) = args.strip_prefix("-C ") {
            let (path, rest) = git_path(tail);
            args = rest;
            dir = resolve_directory(path, dir.as_deref());
            if dir.is_none() {
                break;
            }
        }
        if args.starts_with('-') || (has_path && dir.is_none()) {
            let remaining = format!(" {args} ");
            if remaining.contains(" commit")
                || remaining.contains(" reset")
                || RETARGET
                    .iter()
                    .any(|op| remaining.contains(&format!(" {op}")))
            {
                return Some("git ref mutation with an unresolvable target".into());
            }
            return None;
        }

        let target = RETARGET
            .iter()
            .find_map(|op| args.strip_prefix(op).map(|s| word(s).0));
        if target.is_none() && !args.starts_with("commit") && !args.starts_with("reset") {
            return None;
        }
        let root = assigned_worktree()?;
        let assigned = env::var("AGENT_ASSIGNED_BRANCH").ok();
        let assigned = assigned.as_deref().filter(|branch| {
            let short = branch.strip_prefix("refs/heads/").unwrap_or(branch);
            !matches!(short, "" | "main" | "master") && short != self.protected_base_branch
        });
        let allowed = |branch: &str| {
            Some(branch) == assigned || branch.starts_with(self.allowed_branch_prefix)
        };
        let verified = dir.as_deref().is_some_and(|dir| {
            let actual = git_query(dir, &["rev-parse", "--show-toplevel"])
                .and_then(|s| fs::canonicalize(s).ok());
            actual.is_some()
                && actual == root.canonicalize().ok()
                && git_query(dir, &["symbolic-ref", "--short", "HEAD"]).is_some_and(|s| allowed(&s))
        });
        if !verified {
            return Some("git ref mutation outside assigned worktree".into());
        }
        if let Some(branch) = target {
            if !branch.is_empty()
                && !allowed(branch)
                && !branch.strip_prefix("refs/heads/").is_some_and(allowed)
            {
                return Some(format!(
                    "git ref mutation targets a branch outside {}*",
                    self.allowed_branch_prefix
                ));
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn denied(command: &str) -> bool {
        Options::default().bash(command).is_some()
    }

    #[test]
    fn shell_string_conversion_cannot_hide_the_tool_or_command() {
        let options = Options::default();
        for value in [
            "",
            "{}",
            "null",
            r#"{"tool_name":true}"#,
            r#"{"tool_name":"\u0000"}"#,
        ] {
            assert!(
                matches!(options.inspect(value.as_bytes()), Decision::Invalid),
                "{value}"
            );
        }
        let payload = br#"{"tool_name":"Ba\u0000sh\n","tool_input":{"command":"print\u0000env"}}"#;
        assert!(matches!(options.inspect(payload), Decision::Deny(_)));
    }

    #[test]
    fn operators_keep_redirects_and_mark_only_pipe_targets() {
        let line = "a 2>&1 && b &>c || d >|f; e & f|&g| h";
        assert_eq!(
            segments(line).collect::<Vec<_>>(),
            [
                ("a 2>&1", false),
                ("b &>c", false),
                ("d >|f", false),
                ("e", false),
                ("f", false),
                ("g", true),
                ("h", true)
            ]
        );
        assert!(!denied("a || python\nb |\npython"));
        assert!(denied("a|&python"));
    }

    #[test]
    fn wrappers_and_redirects_do_not_hide_the_command() {
        for command in [
            r"\command /bin/printenv",
            "( exec 2>>log nohup time timeout 2 nice -n 3 env -i X=y 'sudo' id )",
            "{ exec printenv; }",
            "env -i X=y",
            "env X=y make",
            "echo x | xargs nice -5 /bin/cp src $dst",
            "2> /dev/null 0<input bash -c ls",
            "2>/dev/null exec </proc/thread-self/environ",
            "echo ok\nrm\t-rf   . --",
        ] {
            assert!(denied(command), "{command}");
        }
        for command in [
            "xargs printenv",
            "rm -rf ./tmp",
            "command -p printenv",
            "command env X=y make",
        ] {
            assert!(!denied(command), "{command}");
        }
    }

    #[test]
    fn only_program_operands_exempt_piped_interpreters() {
        for args in [
            "python3.12 -X ./option",
            "pypy -W ./option",
            "perl -nIe",
            "ruby -E x.y",
            "node --require ./lib",
            "node --check -",
            "dash -o x.y",
            "0<file python2",
            "ksh --init-file ./file",
            "python -c /dev/fd/0",
            "python 'two words.py'",
        ] {
            assert!(denied(&format!("cat |{args}")), "{args}");
        }
        for args in [
            "python3 -m tool",
            "python2 -c x",
            "perl -0plE",
            "ruby -ane",
            "node --print",
            "dash -c run",
            "pypy3 'file.py'",
            "python ./script",
            "bun",
        ] {
            assert!(!denied(&format!("cat |{args}")), "{args}");
        }
    }

    #[test]
    fn proc_reads_require_a_reader_or_input_operand() {
        for command in [
            "cd -LP -- /proc/self && cat environ",
            "grep -i pat /proc/42/environ",
            "dd if=/proc/self/environ",
            "echo 3< /proc/self/environ",
            "0</proc/self/environ sort",
            "< /proc/self/environ",
        ] {
            assert!(denied(command), "{command}");
        }
        for command in [
            "grep -i /proc/1/environ",
            "echo /proc/self/environ",
            "cat /proc/x/environ",
            "cd /proc/2; cd /; cat environ",
            "echo 10</proc/self/environ",
        ] {
            assert!(!denied(command), "{command}");
        }
    }

    #[test]
    fn option_and_upload_checks_respect_command_context() {
        for command in [
            "git -C . -c a=b --no-pager push origin '-uf'",
            "git push origin +topic",
            "git --git-dir=.git commit",
            "curl -sST secret",
            "wget --body-file=x",
            "curl --json '@file'",
            "curl -Fname=@file",
            "echo ok > $dst",
        ] {
            assert!(denied(command), "{command}");
        }
        for command in [
            "git status -f",
            "git push --follow-tags",
            "git -c a=b status",
            "curl --json x@y",
            "curl --form-string x=@y",
            "wget -T 1",
            "cat .claude/x",
        ] {
            assert!(!denied(command), "{command}");
        }
    }
}
