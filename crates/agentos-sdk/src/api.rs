//! SDK entry points. Only pass AgentSession to a scoped client adapter.
use crate::{
    Result, Scope,
    broker::Broker,
    observe, overview,
    projects::{self, ProjectQuery},
    registry, resources,
    store::{Filter, Store, default_home},
};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

/// Operator authority for a single local state directory. Open one per worker.
pub struct AgentOs {
    db: Store,
}
impl AgentOs {
    pub fn open(home: impl AsRef<Path>) -> Result<Self> {
        Ok(Self {
            db: Store::open(home.as_ref())?,
        })
    }
    pub fn open_default() -> Result<Self> {
        Self::open(default_home()?)
    }
    pub fn home(&self) -> &Path {
        &self.db.home
    }
    /// Serialize writers of the local dashboard export.
    pub fn export_lock(&self) -> Result<impl Drop> {
        self.db.lock("dashboard-render")
    }
    /// Recheck the workspace and membership on each request, including long-lived sessions.
    pub fn bind(&self, scope: Scope) -> AgentSession<'_> {
        AgentSession {
            scope,
            broker: Broker::new(&self.db),
        }
    }
    pub fn register(
        &self,
        space: &str,
        root: &Path,
        agents: Vec<String>,
        write: Vec<String>,
        read: bool,
    ) -> Result<Value> {
        Broker::new(&self.db).register(space, root, agents, write, read)
    }
    pub fn disable(&self, space: &str) -> Result<Value> {
        Broker::new(&self.db).disable(space)
    }
    pub fn permit(
        &self,
        space: &str,
        tool: &str,
        argv: Vec<String>,
        write: Vec<String>,
        timeout: u64,
    ) -> Result<Value> {
        Broker::new(&self.db).permit(space, tool, argv, write, timeout)
    }
    pub fn revoke(&self, space: &str, tool: &str) -> Result<Value> {
        Broker::new(&self.db).revoke(space, tool)
    }
    pub fn inventory(&self, probe: bool) -> Result<Value> {
        resources::inspect(&self.db, probe)
    }
    pub fn events(&self, filter: Filter<'_>, limit: usize) -> Result<Vec<Value>> {
        self.db.events(filter, limit)
    }
    pub fn verify(&self) -> Result<Value> {
        self.db.read_view(|| self.db.verify())
    }
    pub fn acknowledge(&self, run: &str) -> Result<Value> {
        observe::acknowledge(&self.db, run)
    }
    pub fn observe(&self, agent: &str, payload: &Value) -> Result<bool> {
        Ok(self.intercept(agent, payload)? != crate::HookDecision::Ignore)
    }
    /// Decide on a client-supplied tool call. Actual enforcement belongs to the client.
    pub fn intercept(&self, agent: &str, payload: &Value) -> Result<crate::HookDecision> {
        observe::hook(&self.db, agent, payload)
    }
    /// Same as `intercept`, with an out-of-band flag recording that the raw
    /// JSON payload had duplicate object keys before decoding.
    pub fn hook_checked(
        &self,
        agent: &str,
        payload: &Value,
        duplicate_keys: bool,
    ) -> Result<crate::HookDecision> {
        observe::hook_checked(&self.db, agent, payload, duplicate_keys)
    }
    /// Inspect with None, replace with Some(names), clear with Some(vec![]).
    pub fn gate(&self, space: &str, agent: &str, blocked: Option<Vec<String>>) -> Result<Value> {
        observe::gate(&self.db, space, agent, blocked)
    }
    pub fn snapshot(&self, limit: usize) -> Result<Value> {
        overview::snapshot(&self.db, limit)
    }
    pub fn agents(&self) -> Result<Vec<Value>> {
        registry::agents(&self.db)
    }
    pub fn set_registered(&self, id: &str, on: bool) -> Result<Value> {
        registry::set(&self.db, id, on)
    }
    pub fn launch(&self, scope: &Scope, version_only: bool) -> Result<Value> {
        registry::launch(&self.db, &scope.agent, scope, version_only)
    }
    /// Use local mounted volumes when no roots are supplied.
    pub fn scan_projects(&self, roots: &[PathBuf]) -> Result<Value> {
        projects::scan(&self.db, roots)
    }
    pub fn classify_project(&self, group: &str, category: &str) -> Result<Value> {
        projects::classify(&self.db, group, category)
    }
    pub fn projects(&self, query: &ProjectQuery) -> Result<Value> {
        self.db.read_view(|| projects::list(&self.db, query))
    }
    /// Only the first explicit project lookup triggers automatic indexing.
    pub fn discover_projects(
        &self,
        query: &ProjectQuery,
        roots: &[PathBuf],
        refresh: bool,
    ) -> Result<Value> {
        query.validate()?;
        if refresh || !roots.is_empty() || !projects::indexed(&self.db)? {
            self.scan_projects(roots)?;
        }
        self.projects(query)
    }
}

/// Restricted API. The caller cannot switch identities or mutate policy via call().
pub struct AgentSession<'a> {
    scope: Scope,
    broker: Broker<'a>,
}
impl AgentSession<'_> {
    pub fn scope(&self) -> &Scope {
        &self.scope
    }
    pub fn call(&self, op: &str, args: Value) -> Result<Value> {
        self.broker.perform(&self.scope, op, args)
    }
    pub fn context(&self) -> Result<Value> {
        self.call("context", json!({}))
    }
    pub fn resources(&self) -> Result<Value> {
        self.call("resources", json!({}))
    }
    pub fn plan(&self, needs: Value) -> Result<Value> {
        self.call("plan", json!({"needs":needs}))
    }
    pub fn read(&self, path: &str) -> Result<Value> {
        self.call("read", json!({"path":path}))
    }
    pub fn put(&self, path: &str, content: &str, previous: Option<&str>) -> Result<Value> {
        self.call(
            "put",
            json!({"path":path,"content":content,"previous":previous}),
        )
    }
    pub fn run(&self, tool: &str) -> Result<Value> {
        self.call("run", json!({"tool":tool}))
    }
    pub fn report(
        &self,
        effect: &str,
        label: &str,
        result: &str,
        paths: &[String],
    ) -> Result<Value> {
        self.call(
            "report",
            json!({"effect":effect,"label":label,"result":result,"paths":paths}),
        )
    }
}
