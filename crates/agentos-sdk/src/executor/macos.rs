//! Best-effort macOS adaptation for trusted, pinned local tools.
use crate::{
    Result, files,
    store::{Policy, Tool},
};
use std::{path::Path, process::Command};
const SANDBOX: &str = "/usr/bin/sandbox-exec";
pub fn available() -> bool {
    Path::new(SANDBOX).is_file()
}
pub fn command(policy: &Policy, spec: &Tool) -> Result<Command> {
    let mut cmd = Command::new(SANDBOX);
    cmd.args([
        "-D",
        &format!("ROOT={}", policy.root.display()),
        "-D",
        &format!("EXE={}", spec.argv[0]),
    ]);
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
    // Parameters keep paths out of the policy language.
    for (i, folder) in spec.write.iter().enumerate() {
        let path = files::directory(policy, folder)?;
        cmd.args(["-D", &format!("W{i}={}", path.display())]);
        rules.push_str(&format!("(allow file-write* (subpath (param \"W{i}\")))\n"));
    }
    rules.push_str(
        r##"(deny file-write* (regex #"/[.](env|git|ssh|aws|npmrc|netrc|gnupg|kube|agentos)([./]|$)"))
(deny file-read-data (regex #"/[.](env|git|ssh|aws|npmrc|netrc|gnupg|kube|agentos)([./]|$)"))
(deny network*)"##,
    );
    cmd.args(["-p", &rules]).args(&spec.argv);
    Ok(cmd)
}
