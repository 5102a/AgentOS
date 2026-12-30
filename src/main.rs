//! First adapter for AgentOS. State, discovery and decisions belong to the SDK.
mod console;
mod dashboard;
mod hooks;
mod protocol;
use agentos_sdk::{AgentOs, Error, Filter, MAX_BYTES, ProjectQuery, Result, Scope, check};
use clap::{Args, Parser, Subcommand};
use serde_json::{Value, json};
use std::{
    io::{self, Read},
    path::PathBuf,
    process::ExitCode,
};

#[derive(Parser)]
#[command(
    version,
    about = "Local capabilities, scoped execution and activity records for agents"
)]
struct Cli {
    /// Private operator state directory. Keep it outside every registered workspace.
    #[arg(long, global = true)]
    home: Option<PathBuf>,
    #[command(subcommand)]
    cmd: Action,
}
#[derive(Args)]
struct Who {
    space: String,
    #[arg(long)]
    agent: String,
    #[arg(long)]
    task: String,
}
impl Who {
    fn scope(self) -> Result<Scope> {
        Scope::new(&self.space, &self.agent, &self.task)
    }
}
#[derive(Subcommand)]
enum Membership {
    /// Detect installed clients, including those opted out.
    List,
    /// Include a known client on this and subsequent scans.
    Register { id: String },
    /// Exclude a client without uninstalling it or deleting history.
    Unregister { id: String },
}
#[derive(Subcommand)]
enum Action {
    /// Inspect installed harnesses or explicitly change enrollment.
    Agents {
        #[command(subcommand)]
        action: Option<Membership>,
    },
    /// Start an enrolled native client interactively. Its own permissions remain in effect.
    Launch {
        #[command(flatten)]
        who: Who,
        /// Check only that the executable starts, without starting a model session.
        #[arg(long)]
        version_only: bool,
    },
    /// Correct one repository classification. Kept across scans. Does not grant access.
    Classify { group: String, category: String },
    /// Browse Git repositories. The first lookup indexes readable local volumes.
    Projects {
        /// user, managed, temporary or all.
        #[arg(long, default_value = "user")]
        view: String,
        /// Rebuild the index from local volumes.
        #[arg(long)]
        refresh: bool,
        /// Restrict this index rebuild to these roots. Repeatable.
        #[arg(long)]
        root: Vec<PathBuf>,
        #[arg(long, default_value = "")]
        query: String,
        #[arg(long, default_value_t = 0)]
        offset: usize,
        #[arg(long, default_value_t = 80)]
        limit: usize,
    },
    /// Register a workspace as the operator. No reads or writes by default.
    Register {
        space: String,
        root: PathBuf,
        #[arg(long, required = true)]
        agent: Vec<String>,
        #[arg(long)]
        write: Vec<String>,
        #[arg(long)]
        read: bool,
    },
    /// Retire a workspace while retaining its history.
    Disable { space: String },
    /// Pin one exact argument vector. Use -- before the executable.
    Permit {
        space: String,
        tool: String,
        #[arg(long)]
        write: Vec<String>,
        #[arg(long, default_value_t = 30)]
        timeout: u64,
        #[arg(last = true, required = true)]
        argv: Vec<String>,
    },
    /// Remove a previously pinned tool.
    Revoke { space: String, tool: String },
    /// Show capabilities for an agent and task.
    Context(Who),
    /// Check JSON requirements from stdin without executing them.
    Plan(Who),
    /// Inspect the host as seen by an agent.
    Resources(Who),
    /// Inspect the host as the operator. No network requests unless --probe is set.
    Inventory {
        #[arg(long)]
        probe: bool,
    },
    /// Run a named, fixed tool.
    Run {
        #[command(flatten)]
        who: Who,
        tool: String,
    },
    /// Read a workspace UTF-8 file and its digest.
    Read {
        #[command(flatten)]
        who: Who,
        path: String,
    },
    /// Create a UTF-8 file from stdin. Require its previous digest to replace.
    Put {
        #[command(flatten)]
        who: Who,
        path: String,
        #[arg(long)]
        previous: Option<String>,
    },
    /// Record a side effect from a cooperating client.
    Report {
        #[command(flatten)]
        who: Who,
        effect: String,
        label: String,
        #[arg(long)]
        result: String,
        #[arg(long)]
        path: Vec<String>,
    },
    /// Query private event history.
    Events {
        #[arg(long)]
        space: Option<String>,
        #[arg(long)]
        agent: Option<String>,
        #[arg(long)]
        task: Option<String>,
        #[arg(long)]
        run: Option<String>,
        #[arg(long, default_value_t = 100)]
        limit: usize,
    },
    /// Check the journal and list starts without terminal records.
    Verify,
    /// Manually close an unfinished span as unknown, without claiming success.
    Acknowledge { run: String },
    /// Machine and recent event snapshot.
    Status,
    /// Start a temporary loopback console. Treat its session link as private.
    Console {
        #[arg(long, default_value_t = 0)]
        port: u16,
        /// Launch the default browser without printing its private link.
        #[arg(long)]
        open: bool,
        #[arg(long, default_value_t = 1800)]
        idle_seconds: u64,
        #[arg(long,default_value="home",value_parser=["home","resources","tools","network","agents","events","projects"])]
        page: String,
    },
    /// Generate a private, offline HTML console.
    Dashboard {
        #[arg(long, default_value_t = 500)]
        limit: usize,
    },
    /// Start a workspace-bound MCP server on stdin/stdout.
    Mcp(Who),
    /// Inspect or replace exact client tool names denied in a workspace.
    Gate {
        space: String,
        #[arg(long)]
        agent: String,
        #[arg(long, conflicts_with = "clear")]
        deny: Vec<String>,
        #[arg(long)]
        clear: bool,
    },
    /// Print a client hook integration for inspection. Never edits settings.
    Integration { agent: String },
    /// Ingest tool metadata from a supported client via stdin, without logging inputs.
    Hook {
        #[arg(long)]
        agent: String,
    },
}

fn stdin(max: usize) -> Result<Vec<u8>> {
    let mut v = vec![];
    io::stdin()
        .lock()
        .take(max as u64 + 1)
        .read_to_end(&mut v)?;
    check(v.len() <= max, "input_too_large")?;
    Ok(v)
}
fn dispatch(a: Action, os: &AgentOs) -> Result<Value> {
    match a {
        Action::Agents { action } => match action.unwrap_or(Membership::List) {
            Membership::List => Ok(json!(os.agents()?)),
            Membership::Register { id } => os.set_registered(&id, true),
            Membership::Unregister { id } => os.set_registered(&id, false),
        },
        Action::Launch { who, version_only } => os.launch(&who.scope()?, version_only),
        Action::Classify { group, category } => os.classify_project(&group, &category),
        Action::Projects {
            view,
            refresh,
            root,
            query,
            offset,
            limit,
        } => os.discover_projects(
            &ProjectQuery {
                view,
                query,
                offset,
                limit,
            },
            &root,
            refresh,
        ),
        Action::Register {
            space,
            root,
            agent,
            write,
            read,
        } => os.register(&space, &root, agent, write, read),
        Action::Disable { space } => os.disable(&space),
        Action::Permit {
            space,
            tool,
            write,
            timeout,
            argv,
        } => os.permit(&space, &tool, argv, write, timeout),
        Action::Revoke { space, tool } => os.revoke(&space, &tool),
        Action::Context(who) => os.bind(who.scope()?).context(),
        Action::Resources(who) => os.bind(who.scope()?).resources(),
        Action::Inventory { probe } => os.inventory(probe),
        Action::Plan(who) => {
            let needs: Value = serde_json::from_slice(&stdin(65536)?)?;
            os.bind(who.scope()?).plan(needs)
        }
        Action::Run { who, tool } => os.bind(who.scope()?).run(&tool),
        Action::Read { who, path } => os.bind(who.scope()?).read(&path),
        Action::Put {
            who,
            path,
            previous,
        } => {
            let content = String::from_utf8(stdin(MAX_BYTES)?).map_err(|_| Error("not_utf8"))?;
            os.bind(who.scope()?)
                .put(&path, &content, previous.as_deref())
        }
        Action::Report {
            who,
            effect,
            label,
            result,
            path,
        } => os
            .bind(who.scope()?)
            .report(&effect, &label, &result, &path),
        Action::Events {
            space,
            agent,
            task,
            run,
            limit,
        } => {
            let filter = Filter {
                space: space.as_deref(),
                agent: agent.as_deref(),
                task: task.as_deref(),
                run: run.as_deref(),
            };
            Ok(json!(os.events(filter, limit)?))
        }
        Action::Verify => os.verify(),
        Action::Acknowledge { run } => os.acknowledge(&run),
        Action::Status => os.snapshot(20),
        Action::Console {
            port,
            open,
            idle_seconds,
            page,
        } => {
            console::serve(os, port, open, idle_seconds, &page)?;
            Ok(Value::Null)
        }
        Action::Dashboard { limit } => Ok(json!({"path":dashboard::publish(os,limit)?})),
        Action::Mcp(who) => {
            protocol::serve(
                &os.bind(who.scope()?),
                io::stdin().lock(),
                io::stdout().lock(),
            )?;
            Ok(Value::Null)
        }
        Action::Gate {
            space,
            agent,
            deny,
            clear,
        } => os.gate(
            &space,
            &agent,
            if clear || !deny.is_empty() {
                Some(deny)
            } else {
                None
            },
        ),
        Action::Integration { agent } => hooks::integration(&agent, os.home()),
        Action::Hook { agent } => {
            if let Ok(raw) = stdin(8 * 1024 * 1024)
                && let Ok(mut payload) = serde_json::from_slice::<Value>(&raw)
            {
                if hooks::duplicate_keys(&raw)
                    && let Some(map) = payload.as_object_mut()
                {
                    map.insert("__agentos_duplicate_keys".into(), json!(true));
                }
                return Ok(hooks::response(&agent, os.intercept(&agent, &payload)?));
            }
            Ok(Value::Null)
        }
    }
}
fn run(cli: Cli) -> Result<ExitCode> {
    let os = match cli.home {
        Some(p) => AgentOs::open(p)?,
        None => AgentOs::open_default()?,
    };
    let result = dispatch(cli.cmd, &os)?;
    if !result.is_null() {
        println!("{}", serde_json::to_string_pretty(&result)?)
    }
    Ok(
        if matches!(result["status"].as_str(), Some("failed" | "timeout")) {
            ExitCode::FAILURE
        } else {
            ExitCode::SUCCESS
        },
    )
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    let hook = matches!(&cli.cmd, Action::Hook { .. });
    match run(cli) {
        Ok(status) => status,
        Err(_) if hook => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("{}", json!({"error":e.0}));
            ExitCode::from(2)
        }
    }
}
