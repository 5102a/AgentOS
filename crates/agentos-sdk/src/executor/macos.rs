//! Best-effort macOS adaptation for trusted, pinned local tools.
use crate::{
    Result, files,
    store::{Policy, Tool},
};
use std::{
    path::{Path, PathBuf},
    process::Command,
};
const SANDBOX: &str = "/usr/bin/sandbox-exec";
fn require_sandbox(path: &Path) -> Result<()> {
    crate::check(path.is_file(), "backend_unavailable")
}
pub fn available() -> bool {
    require_sandbox(Path::new(SANDBOX)).is_ok()
}
/// Pure policy construction: every external path enters through `-D`
/// parameters, never string-concatenated into the policy language.
fn policy_rules(policy: &Policy, spec: &Tool) -> Result<(String, Vec<(String, PathBuf)>)> {
    let mut rules = r#"(version 1)
(deny default)
(import "system.sb")
(allow process-exec process-fork sysctl-read file-read-metadata)
(allow file-read*
    (subpath "/System") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/usr/share") (subpath "/bin") (subpath "/Library/Apple")
    (subpath "/opt/homebrew/Cellar") (subpath "/usr/local/Cellar")
    (subpath "/Library/Frameworks/Python.framework")
    (literal (param "EXE"))
    (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-write-data (literal "/dev/null"))
"#
    .to_owned();
    if policy.read {
        rules.push_str(r#"(allow file-read* (subpath (param "ROOT")))"#);
        rules.push('\n');
    }
    let mut writes = Vec::new();
    for (i, folder) in spec.write.iter().enumerate() {
        let path = files::directory(policy, folder)?;
        rules.push_str(&format!("(allow file-write* (subpath (param \"W{i}\")))\n"));
        writes.push((format!("W{i}"), path));
    }
    rules.push_str(
        r##"(deny file-write* (regex #"/[.](env|git|ssh|aws|npmrc|netrc|gnupg|kube|agentos)([./]|$)"))
(deny file-read-data (regex #"/[.](env|git|ssh|aws|npmrc|netrc|gnupg|kube|agentos)([./]|$)"))
(deny network*)
(deny network-outbound network-inbound network-bind)"##,
    );
    Ok((rules, writes))
}
pub fn command(policy: &Policy, spec: &Tool) -> Result<Command> {
    let (rules, writes) = policy_rules(policy, spec)?;
    let mut cmd = Command::new(SANDBOX);
    cmd.args([
        "-D",
        &format!("ROOT={}", policy.root.display()),
        "-D",
        &format!("EXE={}", spec.argv[0]),
    ]);
    for (name, path) in writes {
        cmd.args(["-D", &format!("{name}={}", path.display())]);
    }
    cmd.args(["-p", &rules]).args(&spec.argv);
    Ok(cmd)
}
#[cfg(test)]
pub fn rules_text(policy: &Policy, spec: &Tool) -> Result<String> {
    policy_rules(policy, spec).map(|(rules, _)| rules)
}
#[cfg(test)]
mod tests {
    use super::*;
    use crate::files::identity;
    use std::fs;
    fn fixture(read: bool) -> (tempfile::TempDir, Policy, Tool) {
        let base = tempfile::tempdir().unwrap();
        let root = base.path().join("workspace");
        fs::create_dir_all(root.join("out")).unwrap();
        let policy = Policy {
            root: root.canonicalize().unwrap(),
            identity: identity(&root.metadata().unwrap()),
            agents: vec!["worker".into()],
            write: vec!["out".into()],
            read,
            enabled: true,
        };
        let spec = Tool {
            argv: vec!["/usr/bin/true".into()],
            sha256: String::new(),
            write: vec!["out".into()],
            timeout: 5,
        };
        (base, policy, spec)
    }
    #[test]
    fn default_policy_is_network_denied_and_write_scoped() {
        let (_base, policy, spec) = fixture(false);
        let rules = rules_text(&policy, &spec).unwrap();
        assert!(rules.contains("(deny default)"));
        assert!(rules.contains("(deny network*)"));
        assert!(rules.contains("(deny network-outbound network-inbound network-bind)"));
        assert!(rules.contains("(allow file-write* (subpath (param \"W0\")))"));
        assert!(!rules.contains("(allow file-read* (subpath (param \"ROOT\")))"));
        // Raw paths never enter the policy language.
        assert!(!rules.contains(&policy.root.display().to_string()));
        assert_eq!(rules.matches("(allow network").count(), 0);
    }
    #[test]
    fn read_scope_adds_only_root_parameter() {
        let (_base, policy, spec) = fixture(true);
        let rules = rules_text(&policy, &spec).unwrap();
        assert!(rules.contains("(allow file-read* (subpath (param \"ROOT\")))"));
    }
    #[test]
    fn missing_sandbox_exec_is_refused_not_degraded() {
        assert!(require_sandbox(Path::new("/usr/bin/sandbox-exec")).is_ok());
        assert_eq!(
            require_sandbox(Path::new("/nonexistent/sandbox-exec")).unwrap_err(),
            crate::Error("backend_unavailable")
        );
    }
}
