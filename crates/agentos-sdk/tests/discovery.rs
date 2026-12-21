use agentos_sdk::{AgentOs, ProjectQuery, Scope};
use std::{
    fs,
    os::unix::fs::symlink,
    path::{Path, PathBuf},
};

fn git_layout(p: &Path) {
    fs::create_dir_all(p.join("objects")).unwrap();
    fs::create_dir_all(p.join("refs")).unwrap();
    fs::write(p.join("HEAD"), "ref: refs/heads/main\n").unwrap();
}
fn project(dir: &Path, name: &str) -> PathBuf {
    let p = dir.join(name);
    git_layout(&p.join(".git"));
    p
}
#[test]
fn worktrees_share_identity_nested_repos_survive_duplicate_roots() {
    let t = tempfile::tempdir().unwrap();
    let root = t.path().join("work");
    let main = project(&root, "base");
    let nested = project(&main, "nested");
    let linked = root.join("linked");
    let target = main.join(".git/worktrees/linked");
    fs::create_dir_all(&target).unwrap();
    fs::write(target.join("HEAD"), "ref: refs/heads/topic\n").unwrap();
    fs::write(target.join("commondir"), "../..\n").unwrap();
    fs::create_dir(&linked).unwrap();
    fs::write(
        linked.join(".git"),
        "gitdir: ../base/.git/worktrees/linked\n",
    )
    .unwrap();
    git_layout(&root.join("mirror.git"));
    let sub = main.join("sub");
    fs::create_dir(&sub).unwrap();
    git_layout(&main.join(".git/modules/sub"));
    fs::write(sub.join(".git"), "gitdir: ../.git/modules/sub\n").unwrap();
    symlink(&root, main.join("loop")).unwrap();
    let os = AgentOs::open(t.path().join("private")).unwrap();
    let results = os
        .discover_projects(
            &ProjectQuery::default(),
            &[root.clone(), nested, root],
            false,
        )
        .unwrap();
    assert_eq!(results["count"], 4, "{results}");
    assert_eq!(results["scan"]["repositories"], 4);
    let rows = results["rows"].as_array().unwrap();
    let lookup = |suffix: &str| {
        rows.iter()
            .find(|r| r["path"].as_str().unwrap().ends_with(suffix))
            .unwrap()
    };
    let checkouts = lookup("/base")["checkouts"].as_array().unwrap();
    assert_eq!(checkouts.len(), 2);
    assert_eq!(checkouts[0]["kind"], "main");
    assert_eq!(checkouts[1]["kind"], "worktree");
    assert!(checkouts[1]["path"].as_str().unwrap().ends_with("/linked"));
    let by_child = os
        .projects(&ProjectQuery {
            query: "/linked".into(),
            ..Default::default()
        })
        .unwrap();
    assert_eq!(by_child["count"], 1);
    assert_eq!(by_child["rows"][0]["group"], lookup("/base")["group"]);
    assert_eq!(lookup("/mirror.git")["kind"], "bare");
    assert_eq!(lookup("/sub")["kind"], "submodule");
    assert_eq!(
        os.bind(Scope::new("base", "otter", "test").unwrap())
            .context()
            .unwrap_err()
            .0,
        "unknown_workspace"
    );
}
#[test]
fn broken_or_private_markers_are_not_opened_or_treated_as_projects() {
    let t = tempfile::tempdir().unwrap();
    let os = AgentOs::open(t.path().join("state")).unwrap();
    let root = t.path().join("scan");
    let outside = project(t.path(), "external");
    let valid = project(&root, "valid");
    project(&root, ".ssh/skipped");
    project(&root, "account/credentials/skipped");
    for name in ["dangling", "oversized", "indirect", "private-target"] {
        fs::create_dir_all(root.join(name)).unwrap()
    }
    fs::write(root.join("dangling/.git"), "gitdir: ../../external/.git\n").unwrap();
    fs::write(
        root.join("private-target/.git"),
        "gitdir: ../account/credentials/skipped/.git\n",
    )
    .unwrap();
    fs::write(root.join("oversized/.git"), "x".repeat(4097)).unwrap();
    symlink(outside.join(".git"), root.join("indirect/.git")).unwrap();
    let result = os.scan_projects(std::slice::from_ref(&root)).unwrap();
    assert_eq!(result["count"], 1);
    assert_eq!(result["invalid_markers"], 4);
    assert!(os.scan_projects(&[root.join(".ssh/skipped")]).is_err());
    assert!(
        os.scan_projects(&[root.join("account/credentials")])
            .is_err()
    );
    assert!(os.scan_projects(&[root.join("absent")]).is_err());
    let cached = os.projects(&ProjectQuery::default()).unwrap();
    assert_eq!(cached["count"], 1);
    assert!(
        cached["rows"][0]["path"]
            .as_str()
            .unwrap()
            .ends_with("/valid")
    );
    fs::remove_dir_all(valid).unwrap();
    assert_eq!(
        os.discover_projects(&ProjectQuery::default(), &[], false)
            .unwrap()["count"],
        1
    );
    assert_eq!(os.scan_projects(&[root]).unwrap()["count"], 0);
}
#[test]
fn paging_search_and_refresh_are_scoped_to_the_local_index() {
    let t = tempfile::tempdir().unwrap();
    let os = AgentOs::open(t.path().join("state")).unwrap();
    let root = t.path().join("scan");
    for n in 0..12 {
        project(&root, &format!("sample-{n:02}"));
    }
    project(&root, ".cache/dependency");
    let query = ProjectQuery {
        limit: 3,
        offset: 4,
        query: "SAMPLE-".into(),
        ..Default::default()
    };
    let index = os.discover_projects(&query, &[root], false).unwrap();
    assert_eq!(index["scan"]["count"], 13);
    assert_eq!(index["count"], 12);
    assert_eq!(index["rows"].as_array().unwrap().len(), 3);
    assert!(
        index["rows"][0]["path"]
            .as_str()
            .unwrap()
            .ends_with("sample-04")
    );
    assert_eq!(
        os.projects(&ProjectQuery {
            query: "%".into(),
            ..Default::default()
        })
        .unwrap()["count"],
        0
    );
    assert!(
        os.projects(&ProjectQuery {
            limit: 501,
            ..Default::default()
        })
        .is_err()
    );
    assert_eq!(
        os.projects(&ProjectQuery {
            query: "dependency".into(),
            view: "managed".into(),
            ..Default::default()
        })
        .unwrap()["rows"][0]["origin"],
        "managed"
    );
}
#[test]
fn user_projects_exclude_tool_and_temp_repositories_but_overrides_survive_refresh() {
    let t = tempfile::tempdir().unwrap();
    let os = AgentOs::open(t.path().join("state")).unwrap();
    let root = t.path().join("dev");
    project(&root, ".cache/test");
    project(&root, "work/example.aBC32Q");
    project(&root, "my-projects/Homebrew");
    let user = os
        .discover_projects(&ProjectQuery::default(), std::slice::from_ref(&root), false)
        .unwrap();
    assert_eq!(user["count"], 1);
    assert_eq!(user["categories"]["managed"], 1);
    assert_eq!(user["categories"]["temporary"], 1);
    let group = user["rows"][0]["group"].as_str().unwrap();
    os.classify_project(group, "managed").unwrap();
    os.scan_projects(&[root]).unwrap();
    assert_eq!(os.projects(&ProjectQuery::default()).unwrap()["count"], 0);
    os.classify_project(group, "auto").unwrap();
    assert_eq!(os.projects(&ProjectQuery::default()).unwrap()["count"], 1);
    assert!(os.classify_project(group, "bogus").is_err());
    assert!(os.classify_project("bogus", "user").is_err());
}
