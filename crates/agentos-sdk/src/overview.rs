//! Bounded, presentation-independent operator view.
use crate::{
    Result, executor, projects, registry, resources,
    store::{Filter, Store},
};
use serde_json::{Value, json};
use std::env;
pub fn snapshot(db: &Store, limit: usize) -> Result<Value> {
    let (total, free) = resources::capacity(&db.home)?;
    let host = resources::inspect(db, false)?;
    db.read_view(||{
        let integrity=db.head()?;
        Ok(json!({"schema":1,"agents":registry::agents(db)?,"projects":projects::list(db, &projects::ProjectQuery::default())?,"resources":host,"system":env::consts::OS,"arch":env::consts::ARCH,
            "backend":executor::backend(),"cpu_count":host["environment"]["cpu_count"],
            "load":resources::load(),"total_bytes":total,"free_bytes":free,"spaces":db.inventory()?,
            "events":db.events(Filter::default(),limit)?,"pending":integrity["pending"],"integrity":integrity,
            "sampled_at":chrono::Utc::now().timestamp()}))
    })
}
