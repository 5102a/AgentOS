//! Reclaimable exclusive leases over managed local resources (`resource-lease/v1`).
//! A lease records who occupies a resource at which generation. It never grants
//! an SDK permission: writes still go through the SDK authorization path.
use crate::{Error, Result, check, digest, id, sensitive, store::secure_file};
use chrono::{DateTime, Duration, SecondsFormat, Utc};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs,
    io::{Read, Write},
    os::unix::fs::{DirBuilderExt, MetadataExt},
    path::{Path, PathBuf},
};

pub const CONTRACT: &str = "resource-lease/v1";
pub const SCHEMA_VERSION: &str = "agentos.correlation/v1";
/// A lease never grants an SDK permission; every write still needs the SDK path.
pub const GRANTS_SDK_PERMISSION: bool = false;
pub const MIN_TTL_SECONDS: u64 = 1;
pub const MAX_TTL_SECONDS: u64 = 86400;
/// Contract ceiling for `fencing_token` and `generation`.
pub const MAX_GENERATION: u64 = 1_000_000_000;
const MAX_STATE_BYTES: usize = 8 << 20;

/// The managed local resource types this lease engine covers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResourceType {
    LocalBuildSlot,
    LocalSimulator,
    LocalDevice,
    LocalWorkspaceLock,
}
impl ResourceType {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::LocalBuildSlot => "local_build_slot",
            Self::LocalSimulator => "local_simulator",
            Self::LocalDevice => "local_device",
            Self::LocalWorkspaceLock => "local_workspace_lock",
        }
    }
    pub fn parse(text: &str) -> Result<Self> {
        Ok(match text {
            "local_build_slot" => Self::LocalBuildSlot,
            "local_simulator" => Self::LocalSimulator,
            "local_device" => Self::LocalDevice,
            "local_workspace_lock" => Self::LocalWorkspaceLock,
            _ => return Err(Error("invalid_resource_type")),
        })
    }
}
impl Serialize for ResourceType {
    fn serialize<S: Serializer>(&self, s: S) -> std::result::Result<S::Ok, S::Error> {
        s.serialize_str(self.as_str())
    }
}
impl<'de> Deserialize<'de> for ResourceType {
    fn deserialize<D: Deserializer<'de>>(d: D) -> std::result::Result<Self, D::Error> {
        let text = String::deserialize(d)?;
        ResourceType::parse(&text).map_err(serde::de::Error::custom)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LeaseState {
    Active,
    Released,
    Expired,
    Revoked,
}

/// Who holds which resource. Every lease here is exclusive.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LeaseScope {
    pub resource_type: ResourceType,
    pub resource_id: String,
    pub holder: String,
}
impl LeaseScope {
    fn key(resource_type: ResourceType, resource_id: &str) -> String {
        format!(
            "{resource_type}/{resource_id}",
            resource_type = resource_type.as_str()
        )
    }
}

/// One lease record. Timestamps are RFC 3339 with an explicit `Z` zone.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Lease {
    pub lease_id: String,
    pub scope: LeaseScope,
    pub fencing_token: u64,
    pub generation: u64,
    pub ttl_seconds: u64,
    pub acquired_at: String,
    pub idempotency_key: String,
    pub state: LeaseState,
    pub released_at: Option<String>,
    pub revoked_at: Option<String>,
    pub decision_receipt_id: String,
    grants_sdk_permission: bool,
    pub reason: Option<String>,
}
impl Lease {
    /// Constant `false`: holding a lease authorizes nothing beyond occupancy.
    pub fn grants_sdk_permission(&self) -> bool {
        GRANTS_SDK_PERMISSION
    }
    pub fn expires_at(&self) -> Result<DateTime<Utc>> {
        Ok(instant(&self.acquired_at)? + Duration::seconds(self.ttl_seconds as i64))
    }
    fn live(&self, at: DateTime<Utc>) -> Result<bool> {
        Ok(self.state == LeaseState::Active && at < self.expires_at()?)
    }
    /// The `resource-lease/v1` receipt for this record, digest included.
    pub fn receipt(&self, c: &ReceiptContext) -> Result<Value> {
        c.validate()?;
        let revoked = self.state == LeaseState::Revoked;
        let scope = &self.scope;
        let receipt = json!({
            "schema_version": SCHEMA_VERSION,
            "contract": CONTRACT,
            "receipt_id": c.receipt_id,
            "correlation": c.correlation,
            "issued_at": self.acquired_at,
            "expires_at": stamp(self.expires_at()?),
            "status": if revoked { "revoked" } else { "active" },
            "revoked_at": self.revoked_at,
            "provenance": c.provenance,
            "lease": {
                "lease_id": self.lease_id,
                "scope": {
                    "resource_type": scope.resource_type,
                    "resource_id": scope.resource_id,
                    "exclusive": true,
                    "holder": scope.holder,
                },
                "fencing_token": self.fencing_token,
                "generation": self.generation,
                "ttl_seconds": self.ttl_seconds,
                "acquired_at": self.acquired_at,
                "idempotency_key": self.idempotency_key,
                "state": self.state,
                "released_at": self.released_at,
                "decision_receipt_id": self.decision_receipt_id,
                "grants_sdk_permission": GRANTS_SDK_PERMISSION,
                "reason": self.reason,
            },
        });
        // serde_json writes object keys in sorted order, the canonical form the
        // contract digests.
        let mut receipt = receipt;
        receipt["digest"] = json!(format!("sha256:{}", digest(serde_json::to_vec(&receipt)?)));
        Ok(receipt)
    }
}
/// Correlation E fields the caller supplies for one receipt.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Correlation {
    pub project_id: String,
    pub run_id: String,
    pub task_id: String,
    pub dispatch_id: String,
    pub sequence: u32,
    pub parent_receipt_id: Option<String>,
    pub parent_digest: Option<String>,
}
/// Where the receipt comes from. `policy` requires `policy_ref`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Provenance {
    pub tier: String,
    pub issuer: String,
    pub policy_ref: Option<String>,
    pub broker_id: Option<String>,
    pub broker_digest: Option<String>,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReceiptContext {
    pub receipt_id: String,
    pub correlation: Correlation,
    pub provenance: Provenance,
}
impl ReceiptContext {
    fn validate(&self) -> Result<()> {
        let c = &self.correlation;
        let p = &self.provenance;
        identifier(&self.receipt_id, "invalid_receipt_context")?;
        for id in [&c.project_id, &c.run_id, &c.task_id, &c.dispatch_id] {
            identifier(id, "invalid_receipt_context")?;
        }
        check(
            (1..=1_000_000).contains(&c.sequence),
            "invalid_receipt_context",
        )?;
        // Sequence 1 starts the chain; later receipts hang on their parent.
        check(
            (c.sequence == 1) == c.parent_receipt_id.is_none()
                && c.parent_receipt_id.is_some() == c.parent_digest.is_some(),
            "invalid_receipt_context",
        )?;
        if let Some(v) = &c.parent_receipt_id {
            identifier(v, "invalid_receipt_context")?;
        }
        for v in [&c.parent_digest, &p.broker_digest].into_iter().flatten() {
            sha256(v)?;
        }
        check(
            ["policy", "broker", "observed", "reported"].contains(&p.tier.as_str()),
            "invalid_receipt_context",
        )?;
        identifier(&p.issuer, "invalid_receipt_context")?;
        if let Some(v) = &p.policy_ref {
            identifier(v, "invalid_receipt_context")?;
        }
        if let Some(v) = &p.broker_id {
            identifier(v, "invalid_receipt_context")?;
        }
        check(
            p.tier != "policy" || p.policy_ref.is_some(),
            "invalid_receipt_context",
        )?;
        Ok(())
    }
}

/// Parameters of one acquire. `ttl_seconds` is bounded `1..=86400`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LeaseRequest<'a> {
    pub holder: &'a str,
    pub resource_type: ResourceType,
    pub resource_id: &'a str,
    pub ttl_seconds: u64,
    pub idempotency_key: &'a str,
    pub decision_receipt_id: &'a str,
    pub reason: Option<&'a str>,
}
impl LeaseRequest<'_> {
    fn validate(&self) -> Result<()> {
        identifier(self.holder, "invalid_holder")?;
        identifier(self.resource_id, "invalid_resource_id")?;
        identifier(self.decision_receipt_id, "invalid_decision_receipt_id")?;
        check(
            (MIN_TTL_SECONDS..=MAX_TTL_SECONDS).contains(&self.ttl_seconds),
            "invalid_ttl",
        )?;
        let key = self.idempotency_key;
        check(
            (8..=128).contains(&key.len())
                && key.starts_with(|c: char| c.is_ascii_lowercase() || c.is_ascii_digit())
                && key
                    .chars()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || "._:-".contains(c)),
            "invalid_idempotency_key",
        )?;
        if let Some(text) = self.reason {
            check(safe_text(text), "invalid_reason")?;
        }
        Ok(())
    }
}

#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
struct Anchor {
    /// Highest generation granted on the resource; also the fencing ceiling.
    generation: u64,
    lease_id: Option<String>,
}
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    fingerprint: String,
    lease_id: String,
}
#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
struct State {
    schema: u32,
    resources: BTreeMap<String, Anchor>,
    leases: BTreeMap<String, Lease>,
    idempotency: BTreeMap<String, Binding>,
    #[serde(skip)]
    dirty: bool,
}
impl State {
    /// Move overdue active leases to `expired` and free their slots.
    fn sweep(&mut self, at: DateTime<Utc>) -> Result<()> {
        let mut overdue = vec![];
        for l in self.leases.values() {
            if l.state == LeaseState::Active && !l.live(at)? {
                overdue.push((
                    l.lease_id.clone(),
                    LeaseScope::key(l.scope.resource_type, &l.scope.resource_id),
                ));
            }
        }
        self.dirty |= !overdue.is_empty();
        for (id, key) in overdue {
            self.leases
                .get_mut(&id)
                .ok_or(Error("invalid_lease_state"))?
                .state = LeaseState::Expired;
            let a = self
                .resources
                .get_mut(&key)
                .ok_or(Error("invalid_lease_state"))?;
            if a.lease_id.as_deref() == Some(id.as_str()) {
                a.lease_id = None;
            }
        }
        Ok(())
    }
    fn load(path: &Path) -> Result<Self> {
        if !path.try_exists()? {
            return Ok(Self {
                schema: 1,
                ..Self::default()
            });
        }
        let mut bytes = Vec::new();
        secure_file(path, false)?
            .take(MAX_STATE_BYTES as u64 + 1)
            .read_to_end(&mut bytes)?;
        check(bytes.len() <= MAX_STATE_BYTES, "lease_state_too_large")?;
        let state: Self = serde_json::from_slice(&bytes)?;
        check(state.schema == 1, "invalid_lease_state")?;
        // Fail closed on a tampered record that claims SDK permission.
        check(
            state
                .leases
                .values()
                .all(|l| l.grants_sdk_permission == GRANTS_SDK_PERMISSION),
            "sdk_permission_claim",
        )?;
        Ok(state)
    }
    fn save(&self, dir: &Path, target: &Path) -> Result<()> {
        let tmp = dir.join(format!(".{}.tmp", id()));
        let result = (|| -> Result<()> {
            let mut f = secure_file(&tmp, true)?;
            f.write_all(&serde_json::to_vec(self)?)?;
            drop(f);
            // The rename publishes one complete snapshot or none: a crash
            // loses the newest grant, whose holder is then refused as stale,
            // but never shows two active leases. An unreadable snapshot
            // refuses every later operation.
            fs::rename(&tmp, target)?;
            Ok(())
        })();
        if result.is_err() {
            let _ = fs::remove_file(&tmp);
        }
        result
    }
}

/// Lease state in one private directory, serialized by an advisory lock on
/// `leases.lock` so threads and processes cannot grant the same resource twice.
pub struct LeaseRegistry {
    dir: PathBuf,
    state: PathBuf,
}
struct StateLock(std::fs::File);
impl Drop for StateLock {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}
impl LeaseRegistry {
    pub fn open(dir: impl AsRef<Path>) -> Result<Self> {
        let dir = dir.as_ref();
        fs::DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(dir)?;
        let meta = fs::symlink_metadata(dir)?;
        check(
            meta.is_dir()
                && meta.uid() == rustix::process::getuid().as_raw()
                && meta.mode() & 0o077 == 0,
            "unsafe_state_directory",
        )?;
        let dir = dir.canonicalize()?;
        Ok(Self {
            state: dir.join("leases.json"),
            dir,
        })
    }
    /// Run `op` under the lock against the on-disk state, expiring overdue
    /// leases first and persisting whatever changed.
    fn with<T>(&self, op: impl FnOnce(&mut State, DateTime<Utc>) -> Result<T>) -> Result<T> {
        let _lock = StateLock(secure_file(&self.dir.join("leases.lock"), true)?);
        _lock.0.lock()?;
        let mut state = State::load(&self.state)?;
        let at = Utc::now();
        state.sweep(at)?;
        let value = op(&mut state, at)?;
        if state.dirty {
            state.save(&self.dir, &self.state)?;
        }
        Ok(value)
    }
    /// Grant the exclusive lease on one resource. A live lease on the same
    /// resource is `resource_busy`; a reused `idempotency_key` returns the
    /// original grant or reports `idempotency_conflict`.
    pub fn acquire(&self, r: &LeaseRequest<'_>) -> Result<Lease> {
        r.validate()?;
        let fingerprint = digest(serde_json::to_vec(&json!([
            r.holder,
            r.resource_type,
            r.resource_id,
            r.ttl_seconds,
            r.decision_receipt_id,
            r.reason
        ]))?);
        self.with(|state, at| {
            let key = LeaseScope::key(r.resource_type, r.resource_id);
            if let Some(b) = state.idempotency.get(r.idempotency_key) {
                check(b.fingerprint == fingerprint, "idempotency_conflict")?;
                let lease = state
                    .leases
                    .get(&b.lease_id)
                    .ok_or(Error("invalid_lease_state"))?;
                check(lease.live(at)?, "lease_not_active")?;
                return Ok(lease.clone());
            }
            let anchor = state.resources.entry(key).or_default();
            check(anchor.lease_id.is_none(), "resource_busy")?;
            // Every grant is a new lease, so the per-lease and per-resource
            // ceilings coincide and back both fields from one counter.
            let generation = anchor.generation + 1;
            check(generation <= MAX_GENERATION, "fencing_exhausted")?;
            let lease = Lease {
                lease_id: format!("lease-{}", id()),
                scope: LeaseScope {
                    resource_type: r.resource_type,
                    resource_id: r.resource_id.into(),
                    holder: r.holder.into(),
                },
                fencing_token: generation,
                generation,
                ttl_seconds: r.ttl_seconds,
                acquired_at: stamp(at),
                idempotency_key: r.idempotency_key.into(),
                state: LeaseState::Active,
                released_at: None,
                revoked_at: None,
                decision_receipt_id: r.decision_receipt_id.into(),
                grants_sdk_permission: GRANTS_SDK_PERMISSION,
                reason: r.reason.map(str::to_owned),
            };
            anchor.generation = generation;
            anchor.lease_id = Some(lease.lease_id.clone());
            state.idempotency.insert(
                r.idempotency_key.into(),
                Binding {
                    fingerprint,
                    lease_id: lease.lease_id.clone(),
                },
            );
            state.leases.insert(lease.lease_id.clone(), lease.clone());
            state.dirty = true;
            Ok(lease)
        })
    }
    /// Holder check for `(lease_id, fencing_token)`: the record must exist and
    /// the token must be its own, so a stale holder is always rejected.
    fn holder<'a>(state: &'a State, lease_id: &str, fencing_token: u64) -> Result<&'a Lease> {
        let lease = state
            .leases
            .get(lease_id)
            .ok_or(Error("stale_generation"))?;
        check(lease.fencing_token == fencing_token, "stale_generation")?;
        Ok(lease)
    }
    /// Confirm the holder still owns a live lease.
    pub fn verify(&self, lease_id: &str, fencing_token: u64) -> Result<Lease> {
        self.with(|state, at| {
            let lease = Self::holder(state, lease_id, fencing_token)?;
            check(lease.live(at)?, "lease_not_active")?;
            Ok(lease.clone())
        })
    }
    /// Release the slot. Repeating a release of the same `(lease_id,
    /// fencing_token)` is idempotent and never touches a newer lease.
    pub fn release(&self, lease_id: &str, fencing_token: u64) -> Result<Lease> {
        self.with(|state, at| {
            let lease = Self::holder(state, lease_id, fencing_token)?;
            if lease.state == LeaseState::Released {
                return Ok(lease.clone());
            }
            check(lease.live(at)?, "lease_not_active")?;
            let scope = lease.scope.clone();
            let lease = state
                .leases
                .get_mut(lease_id)
                .ok_or(Error("stale_generation"))?;
            lease.state = LeaseState::Released;
            lease.released_at = Some(stamp(at));
            let anchor = state
                .resources
                .get_mut(&LeaseScope::key(scope.resource_type, &scope.resource_id));
            if let Some(a) = anchor.filter(|a| a.lease_id.as_deref() == Some(lease_id)) {
                a.lease_id = None;
            }
            state.dirty = true;
            Ok(lease.clone())
        })
    }
    /// Extend a live lease; `ttl_seconds` is the new total lifetime since
    /// acquisition and must exceed the current one. Only the holder may renew.
    pub fn renew(&self, lease_id: &str, fencing_token: u64, ttl_seconds: u64) -> Result<Lease> {
        check(
            (MIN_TTL_SECONDS..=MAX_TTL_SECONDS).contains(&ttl_seconds),
            "invalid_ttl",
        )?;
        self.with(|state, at| {
            let lease = Self::holder(state, lease_id, fencing_token)?;
            check(lease.live(at)?, "lease_not_active")?;
            check(ttl_seconds > lease.ttl_seconds, "invalid_ttl")?;
            let lease = state
                .leases
                .get_mut(lease_id)
                .ok_or(Error("stale_generation"))?;
            lease.ttl_seconds = ttl_seconds;
            state.dirty = true;
            Ok(lease.clone())
        })
    }
    /// Coordinator action: end a live lease immediately and free its slot.
    /// The holder's token is rejected from here on.
    pub fn revoke(&self, lease_id: &str) -> Result<Lease> {
        self.with(|state, at| {
            let lease = state.leases.get(lease_id).ok_or(Error("unknown_lease"))?;
            check(lease.live(at)?, "lease_not_active")?;
            let scope = lease.scope.clone();
            let lease = state
                .leases
                .get_mut(lease_id)
                .ok_or(Error("unknown_lease"))?;
            lease.state = LeaseState::Revoked;
            lease.revoked_at = Some(stamp(at));
            let anchor = state
                .resources
                .get_mut(&LeaseScope::key(scope.resource_type, &scope.resource_id));
            if let Some(a) = anchor.filter(|a| a.lease_id.as_deref() == Some(lease_id)) {
                a.lease_id = None;
            }
            state.dirty = true;
            Ok(lease.clone())
        })
    }
    /// Read one record in any state.
    pub fn lease(&self, lease_id: &str) -> Result<Lease> {
        self.with(|state, _| {
            state
                .leases
                .get(lease_id)
                .cloned()
                .ok_or(Error("unknown_lease"))
        })
    }
    /// The live holder of a resource, if any.
    pub fn active(&self, resource_type: ResourceType, resource_id: &str) -> Result<Option<Lease>> {
        identifier(resource_id, "invalid_resource_id")?;
        self.with(|state, _| {
            let id = state
                .resources
                .get(&LeaseScope::key(resource_type, resource_id))
                .and_then(|a| a.lease_id.as_deref());
            Ok(id.and_then(|id| state.leases.get(id).cloned()))
        })
    }
}

/// Contract identifier: `^[a-z][a-z0-9._-]*$`, 2..=64. The charset admits no
/// slash, so neither absolute paths nor `..` traversal can be expressed.
fn identifier<'a>(text: &'a str, code: &'static str) -> Result<&'a str> {
    check(
        (2..=64).contains(&text.len())
            && text.starts_with(|c: char| c.is_ascii_lowercase())
            && text
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || "._-".contains(c)),
        code,
    )?;
    Ok(text)
}
/// Contract `safe_text`: 1..=200 chars, no path separators or control
/// characters, and none of the key, credential or authorization words.
fn safe_text(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    (1..=200).contains(&text.chars().count())
        && !text.contains(['/', '\\'])
        && !text.chars().any(char::is_control)
        && !sensitive(text)
        && ![
            "apikey",
            "token",
            "secret",
            "password",
            "credential",
            "bearer",
            "authorization",
        ]
        .iter()
        .any(|w| lower.contains(w))
}
fn sha256(text: &str) -> Result<()> {
    let hex = text.strip_prefix("sha256:").unwrap_or_default();
    check(
        hex.len() == 64
            && hex
                .chars()
                .all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c)),
        "invalid_receipt_context",
    )
}
fn instant(text: &str) -> Result<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(text)
        .map(|t| t.with_timezone(&Utc))
        .map_err(|_| Error("invalid_lease_state"))
}
fn stamp(at: DateTime<Utc>) -> String {
    at.to_rfc3339_opts(SecondsFormat::Millis, true)
}
