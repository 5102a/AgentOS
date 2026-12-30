//! Reclaimable exclusive leases over managed local resources (`resource-lease/v1`).
//! A lease records who occupies a resource at which generation. It never grants
//! an SDK permission: writes still go through the SDK authorization path.
use crate::{Error, Result, check, digest, id, sensitive};
use chrono::{DateTime, Datelike, SecondsFormat, TimeDelta, Utc};
use libc::{
    O_CLOEXEC, O_CREAT, O_DIRECTORY, O_EXCL, O_NOFOLLOW, O_NONBLOCK, O_RDONLY, O_RDWR, O_WRONLY,
    mode_t,
};
use serde::{
    Deserialize, Deserializer, Serialize, Serializer,
    de::{self, MapAccess, SeqAccess, Visitor},
};
use serde_json::{Number, Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::{CStr, CString},
    fmt,
    fs::{self, File},
    io::{self, Read, Write},
    os::unix::ffi::OsStrExt,
    os::unix::fs::{DirBuilderExt, MetadataExt},
    os::unix::io::{AsRawFd, FromRawFd},
    path::{Component, Path, PathBuf},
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
/// Room `save` keeps below [`MAX_STATE_BYTES`] after a state-growing
/// operation, so the later `released_at` / `revoked_at` stamp of that lease
/// can always be persisted: `verify`, `release` and `revoke` never deadlock
/// on the capacity ceiling.
const STATE_HEADROOM: usize = 512;
/// Years the frozen contract accepts in an RFC 3339 instant.
const MIN_YEAR: i32 = 1;
const MAX_YEAR: i32 = 9999;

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
    /// Every idempotency key this lease ever bound, oldest first: the grant
    /// key, then each renewal key. The last one is `idempotency_key`. A key
    /// is never released, so a replay of any of them can be told apart from
    /// a fresh request.
    #[serde(default)]
    pub keys: Vec<String>,
    /// The fencing token the holder held before a terminal transition
    /// (`release` / `revoke`) advanced the record. `None` while the lease has
    /// never been terminated.
    #[serde(default)]
    pub prior_token: Option<u64>,
}
impl Lease {
    /// Constant `false`: holding a lease authorizes nothing beyond occupancy.
    pub fn grants_sdk_permission(&self) -> bool {
        GRANTS_SDK_PERMISSION
    }
    pub fn expires_at(&self) -> Result<DateTime<Utc>> {
        let seconds = i64::try_from(self.ttl_seconds).map_err(|_| Error("invalid_ttl"))?;
        let ttl = TimeDelta::try_seconds(seconds).ok_or(Error("invalid_ttl"))?;
        let end = instant(&self.acquired_at)?
            .checked_add_signed(ttl)
            .ok_or(Error("invalid_lease_state"))?;
        check(
            (MIN_YEAR..=MAX_YEAR).contains(&end.year()),
            "invalid_lease_state",
        )?;
        Ok(end)
    }
    /// Every field as the contract constrains it. Run on load, so a state
    /// file edited by hand is refused before it can produce a receipt.
    fn validate(&self) -> Result<()> {
        identifier(&self.lease_id, "invalid_lease_state")?;
        identifier(&self.scope.holder, "invalid_lease_state")?;
        identifier(&self.scope.resource_id, "invalid_lease_state")?;
        identifier(&self.decision_receipt_id, "invalid_lease_state")?;
        check(
            (MIN_TTL_SECONDS..=MAX_TTL_SECONDS).contains(&self.ttl_seconds),
            "invalid_lease_state",
        )?;
        check(
            valid_idempotency_key(&self.idempotency_key),
            "invalid_lease_state",
        )?;
        check(
            self.generation >= 1
                && self.generation <= MAX_GENERATION
                && self.fencing_token == self.generation,
            "invalid_lease_state",
        )?;
        check(
            self.grants_sdk_permission == GRANTS_SDK_PERMISSION,
            "sdk_permission_claim",
        )?;
        // The key history is the reverse half of the `idempotency` table: an
        // emptied or trimmed table is a corrupt snapshot, not a free key.
        let unique: BTreeSet<_> = self.keys.iter().collect();
        check(
            !self.keys.is_empty()
                && unique.len() == self.keys.len()
                && self.keys.last() == Some(&self.idempotency_key)
                && self.keys.iter().all(|k| valid_idempotency_key(k)),
            "invalid_lease_state",
        )?;
        // Only a terminated lease remembers the token its holder presented.
        let terminated = matches!(self.state, LeaseState::Released | LeaseState::Revoked);
        check(
            self.prior_token.is_some() == terminated
                && self
                    .prior_token
                    .is_none_or(|p| p >= 1 && p <= self.fencing_token),
            "invalid_lease_state",
        )?;
        if let Some(text) = &self.reason {
            check(safe_text(text), "invalid_lease_state")?;
        }
        let (released, revoked) = match self.state {
            LeaseState::Active | LeaseState::Expired => (false, false),
            LeaseState::Released => (true, false),
            LeaseState::Revoked => (false, true),
        };
        check(
            self.released_at.is_some() == released && self.revoked_at.is_some() == revoked,
            "invalid_lease_state",
        )?;
        for text in [
            &Some(self.acquired_at.clone()),
            &self.released_at,
            &self.revoked_at,
        ]
        .into_iter()
        .flatten()
        {
            instant(text)?;
        }
        // Also bounds the expiry, so no receipt can carry a year above 9999.
        self.expires_at()?;
        Ok(())
    }
    fn live(&self, at: DateTime<Utc>) -> Result<bool> {
        Ok(self.state == LeaseState::Active && at < self.expires_at()?)
    }
    /// The `resource-lease/v1` receipt for this record, digest included.
    pub fn receipt(&self, c: &ReceiptContext) -> Result<Value> {
        c.validate()?;
        self.validate()?;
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
        receipt_identifier(&self.receipt_id)?;
        for id in [&c.project_id, &c.run_id, &c.task_id, &c.dispatch_id] {
            receipt_identifier(id)?;
        }
        // A receipt is never its own parent.
        check(
            c.parent_receipt_id.as_deref() != Some(self.receipt_id.as_str()),
            "invalid_receipt_context",
        )?;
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
            receipt_identifier(v)?;
        }
        for v in [&c.parent_digest, &p.broker_digest].into_iter().flatten() {
            sha256(v)?;
        }
        check(
            ["policy", "broker", "observed", "reported"].contains(&p.tier.as_str()),
            "invalid_receipt_context",
        )?;
        receipt_identifier(&p.issuer)?;
        if let Some(v) = &p.policy_ref {
            receipt_identifier(v)?;
        }
        // Only the broker tier carries a broker identity, and the broker tier
        // carries both halves of it: a receipt the frozen validator would call
        // `broker_spoof` is never produced here.
        check(
            p.tier == "broker" || (p.broker_id.is_none() && p.broker_digest.is_none()),
            "invalid_receipt_context",
        )?;
        check(
            p.tier != "broker" || (p.broker_id.is_some() && p.broker_digest.is_some()),
            "invalid_receipt_context",
        )?;
        if let Some(v) = &p.broker_id {
            receipt_identifier(v)?;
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
        check(
            valid_idempotency_key(self.idempotency_key),
            "invalid_idempotency_key",
        )?;
        if let Some(text) = self.reason {
            check(safe_text(text), "invalid_reason")?;
        }
        Ok(())
    }
}

/// Ceiling of one resource, keyed by `resource_id` alone: a resource is
/// occupied whatever its type, so two types can never hold the same id.
#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Anchor {
    /// Highest generation granted on the resource; also the fencing ceiling.
    generation: u64,
    /// The live holder, if any.
    lease_id: Option<String>,
}
/// One bound idempotency key. The fingerprint is recomputed from the lease
/// record and `ttl_seconds` on every load, so a snapshot that repoints a key
/// at another resource or another grant is refused instead of replayed.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    fingerprint: String,
    lease_id: String,
    /// The generation the key was bound at. A replay of a key bound at an
    /// earlier generation is `stale_generation`, never a new grant.
    generation: u64,
    /// The `ttl_seconds` the key was used with.
    ttl_seconds: u64,
    /// `true` for the key of the original grant, `false` for a renewal key.
    grant: bool,
}
/// The fingerprint `acquire` binds to a grant key.
fn grant_fingerprint(l: &Lease, ttl_seconds: u64) -> Result<String> {
    Ok(digest(serde_json::to_vec(&json!([
        l.scope.holder,
        l.scope.resource_type,
        l.scope.resource_id,
        ttl_seconds,
        l.decision_receipt_id,
        l.reason
    ]))?))
}
/// The fingerprint `renew` binds to a renewal key.
fn renewal_fingerprint(lease_id: &str, ttl_seconds: u64) -> Result<String> {
    Ok(digest(serde_json::to_vec(&json!([lease_id, ttl_seconds]))?))
}
#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct State {
    schema: u32,
    resources: BTreeMap<String, Anchor>,
    leases: BTreeMap<String, Lease>,
    idempotency: BTreeMap<String, Binding>,
    #[serde(skip)]
    dirty: bool,
}
impl State {
    const KEYS: [&'static str; 4] = ["idempotency", "leases", "resources", "schema"];
    /// Move overdue active leases to `expired` and free their slots.
    fn sweep(&mut self, at: DateTime<Utc>) -> Result<()> {
        let mut overdue = vec![];
        for l in self.leases.values() {
            if l.state == LeaseState::Active && !l.live(at)? {
                overdue.push((l.lease_id.clone(), l.scope.resource_id.clone()));
            }
        }
        self.dirty |= !overdue.is_empty();
        for (id, resource_id) in overdue {
            self.leases
                .get_mut(&id)
                .ok_or(Error("invalid_lease_state"))?
                .state = LeaseState::Expired;
            self.free(&resource_id, &id)?;
        }
        Ok(())
    }
    /// Drop the anchor's holder if it is `lease_id`.
    fn free(&mut self, resource_id: &str, lease_id: &str) -> Result<()> {
        let a = self
            .resources
            .get_mut(resource_id)
            .ok_or(Error("invalid_lease_state"))?;
        if a.lease_id.as_deref() == Some(lease_id) {
            a.lease_id = None;
        }
        Ok(())
    }
    /// Every lease, anchor and binding consistent with the others, so a
    /// hand-edited snapshot can never show two holders of one resource.
    fn audit(&self) -> Result<()> {
        for (key, l) in &self.leases {
            l.validate()?;
            check(key == &l.lease_id, "invalid_lease_state")?;
            let a = self
                .resources
                .get(&l.scope.resource_id)
                .ok_or(Error("invalid_lease_state"))?;
            check(
                a.generation >= l.generation && a.generation <= MAX_GENERATION,
                "invalid_lease_state",
            )?;
            match l.state {
                LeaseState::Active => check(
                    a.lease_id.as_deref() == Some(&l.lease_id) && a.generation == l.generation,
                    "invalid_lease_state",
                )?,
                _ => check(
                    a.lease_id.as_deref() != Some(&l.lease_id),
                    "invalid_lease_state",
                )?,
            }
        }
        for (resource_id, a) in &self.resources {
            check(a.generation <= MAX_GENERATION, "invalid_lease_state")?;
            if let Some(id) = &a.lease_id {
                let l = self.leases.get(id).ok_or(Error("invalid_lease_state"))?;
                check(
                    l.scope.resource_id == *resource_id && l.state == LeaseState::Active,
                    "invalid_lease_state",
                )?;
            }
        }
        // Forward: every binding names a lease that exists, owns this key, and
        // still hashes to the fingerprint the key was bound with. A snapshot
        // that repoints `K1` at another resource cannot survive this.
        let mut grants: BTreeMap<&str, usize> = BTreeMap::new();
        for (key, b) in &self.idempotency {
            let l = self
                .leases
                .get(&b.lease_id)
                .ok_or(Error("invalid_lease_state"))?;
            check(l.keys.contains(key), "invalid_lease_state")?;
            check(
                b.generation >= 1
                    && b.generation <= l.generation
                    && (MIN_TTL_SECONDS..=MAX_TTL_SECONDS).contains(&b.ttl_seconds)
                    && b.ttl_seconds <= l.ttl_seconds,
                "invalid_lease_state",
            )?;
            let expected = if b.grant {
                *grants.entry(b.lease_id.as_str()).or_default() += 1;
                grant_fingerprint(l, b.ttl_seconds)?
            } else {
                renewal_fingerprint(&l.lease_id, b.ttl_seconds)?
            };
            check(b.fingerprint == expected, "invalid_lease_state")?;
        }
        // Reverse: every key a lease declares is still in the table and points
        // back at it, so an emptied or trimmed `idempotency` fails closed.
        let mut bound: BTreeMap<&str, usize> = BTreeMap::new();
        for b in self.idempotency.values() {
            *bound.entry(b.lease_id.as_str()).or_default() += 1;
        }
        for (id, l) in &self.leases {
            check(
                bound.get(id.as_str()) == Some(&l.keys.len()),
                "invalid_lease_state",
            )?;
            check(grants.get(id.as_str()) == Some(&1), "invalid_lease_state")?;
            for key in &l.keys {
                let b = self
                    .idempotency
                    .get(key)
                    .ok_or(Error("invalid_lease_state"))?;
                check(&b.lease_id == id, "invalid_lease_state")?;
            }
        }
        Ok(())
    }
}

/// A JSON value read without losing duplicate keys. `serde_json::Value`
/// silently keeps the last one, which would let a snapshot hide an earlier
/// `grants_sdk_permission: true` behind a later `false`.
#[derive(Debug, Serialize)]
#[serde(untagged)]
enum Strict {
    Null,
    Bool(bool),
    Number(Number),
    String(String),
    Array(Vec<Strict>),
    Object(BTreeMap<String, Strict>),
}
impl<'de> Deserialize<'de> for Strict {
    fn deserialize<D: Deserializer<'de>>(d: D) -> std::result::Result<Self, D::Error> {
        struct StrictVisitor;
        impl<'de> Visitor<'de> for StrictVisitor {
            type Value = Strict;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("any JSON value without duplicate keys")
            }
            fn visit_unit<E: de::Error>(self) -> std::result::Result<Strict, E> {
                Ok(Strict::Null)
            }
            fn visit_bool<E: de::Error>(self, v: bool) -> std::result::Result<Strict, E> {
                Ok(Strict::Bool(v))
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> std::result::Result<Strict, E> {
                Ok(Strict::Number(v.into()))
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> std::result::Result<Strict, E> {
                Ok(Strict::Number(v.into()))
            }
            fn visit_f64<E: de::Error>(self, v: f64) -> std::result::Result<Strict, E> {
                Number::from_f64(v)
                    .map(Strict::Number)
                    .ok_or_else(|| E::custom("non-finite number"))
            }
            fn visit_str<E: de::Error>(self, v: &str) -> std::result::Result<Strict, E> {
                Ok(Strict::String(v.to_owned()))
            }
            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Strict, A::Error> {
                let mut out = vec![];
                while let Some(v) = a.next_element()? {
                    out.push(v);
                }
                Ok(Strict::Array(out))
            }
            fn visit_map<A: MapAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Strict, A::Error> {
                let mut out = BTreeMap::new();
                while let Some(k) = a.next_key::<String>()? {
                    let v = a.next_value()?;
                    if out.insert(k, v).is_some() {
                        return Err(de::Error::custom("duplicate key"));
                    }
                }
                Ok(Strict::Object(out))
            }
        }
        d.deserialize_any(StrictVisitor)
    }
}
/// Whether the raw text contains a `grants_sdk_permission` key set to `true`
/// anywhere, including under a duplicate key that parsing would hide.
fn claims_sdk_permission(bytes: &[u8]) -> bool {
    const KEY: &[u8] = br#""grants_sdk_permission""#;
    let mut rest = bytes;
    while let Some(at) = find(rest, KEY) {
        let mut tail = &rest[at + KEY.len()..];
        rest = tail;
        tail = skip_space(tail);
        if tail.first() == Some(&b':') {
            let tail = skip_space(&tail[1..]);
            if tail.starts_with(b"true")
                && !tail[4..].first().is_some_and(u8::is_ascii_alphanumeric)
            {
                return true;
            }
        }
    }
    false
}
fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}
fn skip_space(bytes: &[u8]) -> &[u8] {
    let n = bytes
        .iter()
        .take_while(|b| matches!(b, b' ' | b'\t' | b'\n' | b'\r'))
        .count();
    &bytes[n..]
}
/// The only symlinks a state path may cross: the fixed root aliases macOS
/// installs. Nothing else, whatever `TMPDIR` says, and never a link the
/// caller or another user put in the middle of the path.
const SYSTEM_ALIASES: [(&str, &str); 3] = [
    ("/var", "/private/var"),
    ("/tmp", "/private/tmp"),
    ("/etc", "/private/etc"),
];
/// Check one level of a state path. Returns the path to continue from when a
/// fixed system alias was crossed, and refuses every other symlink.
fn walk_component(walked: &Path, create: bool) -> Result<Option<PathBuf>> {
    let meta = match fs::symlink_metadata(walked) {
        Ok(meta) => meta,
        Err(e) if e.kind() == io::ErrorKind::NotFound && create => {
            match fs::DirBuilder::new().mode(0o700).create(walked) {
                Ok(()) => {}
                // Another process created this level first: the ownership,
                // mode and type checks below still decide whether it is ours.
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
                Err(e) => return Err(e.into()),
            }
            fs::symlink_metadata(walked).map_err(Error::from)?
        }
        Err(e) => return Err(e.into()),
    };
    if meta.file_type().is_symlink() {
        let (_, to) = SYSTEM_ALIASES
            .iter()
            .find(|(from, _)| Path::new(from) == walked)
            .ok_or(Error("unsafe_state_directory"))?;
        let target = PathBuf::from(to);
        check(
            fs::symlink_metadata(&target).is_ok_and(|m| m.is_dir())
                && walked.canonicalize().is_ok_and(|c| c == target),
            "unsafe_state_directory",
        )?;
        return Ok(Some(target));
    }
    check(meta.is_dir(), "unsafe_state_directory")?;
    Ok(None)
}
/// The private state directory, held by descriptor. Every file is opened
/// relative to this descriptor (`openat`, `O_NOFOLLOW`), and the path is
/// re-checked against the descriptor's `(dev, ino)` before each use.
struct StateDir {
    path: PathBuf,
    file: File,
    dev: u64,
    ino: u64,
}
impl StateDir {
    /// Create or adopt the directory. Trailing slashes are dropped and a
    /// symlink is never followed: the only exception is a system alias such
    /// as `/var` on macOS, i.e. a symlink that resolves onto an ancestor of
    /// the system temporary directory.
    fn adopt(requested: &Path) -> Result<Self> {
        let absolute = if requested.is_absolute() {
            requested.to_path_buf()
        } else {
            std::env::current_dir()?.join(requested)
        };
        // Drop trailing `/` and `.`: `link/` would otherwise inspect the
        // symlink's target instead of refusing the link itself.
        let mut path = PathBuf::new();
        for component in absolute.components() {
            match component {
                Component::RootDir => path.push(Component::RootDir),
                Component::CurDir => {}
                Component::Normal(part) => path.push(part),
                Component::ParentDir | Component::Prefix(_) => {
                    return Err(Error("unsafe_state_directory"));
                }
            }
        }
        check(path.has_root(), "unsafe_state_directory")?;
        // Every level of the path is checked on its own; the only symlink that
        // may be crossed is a fixed root alias of the operating system.
        let mut walked = PathBuf::new();
        for component in path.components() {
            walked.push(component);
            if let Some(target) = walk_component(&walked, true)? {
                walked = target;
            }
        }
        let c_path = CString::new(path.as_os_str().as_bytes())
            .map_err(|_| Error("unsafe_state_directory"))?;
        // SAFETY: `c_path` is NUL-terminated and lives for the call;
        // `O_NOFOLLOW` and `O_DIRECTORY` refuse a symlink or a non-directory.
        let fd = unsafe {
            libc::open(
                c_path.as_ptr(),
                O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error().into());
        }
        // SAFETY: `fd` is a fresh, owned descriptor.
        let file = unsafe { File::from_raw_fd(fd) };
        let meta = file.metadata()?;
        check(
            meta.is_dir()
                && meta.uid() == rustix::process::getuid().as_raw()
                && meta.mode() & 0o777 == 0o700,
            "unsafe_state_directory",
        )?;
        Ok(Self {
            path,
            file,
            dev: meta.dev(),
            ino: meta.ino(),
        })
    }
    /// Refuse the directory once anything about it changed since `open`: the
    /// path replaced or turned into a symlink, the owner or the mode.
    fn recheck(&self) -> Result<()> {
        // The whole chain is walked again under the lock: a parent moved away
        // and replaced by a symlink back to the same inode is refused here,
        // not only a change to the final component.
        let mut walked = PathBuf::new();
        for component in self.path.components() {
            walked.push(component);
            if let Some(target) = walk_component(&walked, false)? {
                walked = target;
            }
        }
        let meta = fs::symlink_metadata(&walked)?;
        let held = self.file.metadata()?;
        check(
            meta.is_dir()
                && meta.uid() == rustix::process::getuid().as_raw()
                && meta.mode() & 0o777 == 0o700
                && (meta.dev(), meta.ino()) == (self.dev, self.ino)
                && (held.dev(), held.ino()) == (self.dev, self.ino),
            "unsafe_state_directory",
        )
    }
    /// Open `name` relative to the held descriptor, never through the path,
    /// so a replaced directory cannot redirect a lease file.
    fn open(&self, name: &CStr, flags: libc::c_int, mode: mode_t) -> io::Result<File> {
        // SAFETY: `name` is NUL-terminated and the descriptor is owned by
        // `self.file`, which outlives the call.
        let fd = unsafe {
            libc::openat(
                self.file.as_raw_fd(),
                name.as_ptr(),
                flags | O_CLOEXEC,
                mode as libc::c_uint,
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: `fd` is a fresh, owned descriptor.
        Ok(unsafe { File::from_raw_fd(fd) })
    }
}
/// The only kind of file lease state is read from or written to.
fn private_file(file: &File) -> Result<()> {
    let st = file.metadata()?;
    check(
        st.is_file()
            && st.nlink() == 1
            && st.mode() & 0o777 == 0o600
            && st.uid() == rustix::process::getuid().as_raw(),
        "unsafe_state_file",
    )
}

/// Lease state in one private directory, serialized by an advisory lock on
/// `leases.lock` so threads and processes cannot grant the same resource twice.
pub struct LeaseRegistry {
    dir: StateDir,
}
struct StateLock(File);
impl Drop for StateLock {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}
const STATE_FILE: &CStr = c"leases.json";
const LOCK_FILE: &CStr = c"leases.lock";
impl LeaseRegistry {
    pub fn open(dir: impl AsRef<Path>) -> Result<Self> {
        Ok(Self {
            dir: StateDir::adopt(dir.as_ref())?,
        })
    }
    /// Open `leases.lock`, creating it only when absent. Creating an existing
    /// file on Darwin intermittently fails with `ENOENT` under contention, so
    /// the steady state is a plain open and creation is `O_EXCL` with a retry.
    fn lock_file(&self) -> Result<File> {
        let flags = O_RDWR | O_NOFOLLOW | O_NONBLOCK;
        for _ in 0..4 {
            match self.dir.open(LOCK_FILE, flags, 0) {
                Ok(file) => return Ok(file),
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    match self.dir.open(LOCK_FILE, flags | O_CREAT | O_EXCL, 0o600) {
                        Ok(file) => return Ok(file),
                        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
                        Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                        Err(e) => return Err(e.into()),
                    }
                }
                Err(e) => return Err(e.into()),
            }
        }
        Err(Error("io_error"))
    }
    /// Read the snapshot. A missing file is the first run; an existing one
    /// is accepted only when it is exactly one valid snapshot.
    fn load(&self) -> Result<State> {
        let file = match self
            .dir
            .open(STATE_FILE, O_RDONLY | O_NOFOLLOW | O_NONBLOCK, 0)
        {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Ok(State {
                    schema: 1,
                    ..State::default()
                });
            }
            Err(e) => return Err(e.into()),
        };
        private_file(&file)?;
        let mut bytes = Vec::new();
        file.take(MAX_STATE_BYTES as u64 + 1)
            .read_to_end(&mut bytes)?;
        check(bytes.len() <= MAX_STATE_BYTES, "lease_state_too_large")?;
        check(!claims_sdk_permission(&bytes), "sdk_permission_claim")?;
        let mut de = serde_json::Deserializer::from_slice(&bytes);
        let strict = Strict::deserialize(&mut de).map_err(|_| Error("invalid_lease_state"))?;
        de.end().map_err(|_| Error("invalid_lease_state"))?;
        let Strict::Object(top) = strict else {
            return Err(Error("invalid_lease_state"));
        };
        let keys: BTreeSet<_> = top.keys().map(String::as_str).collect();
        check(keys == State::KEYS.into(), "invalid_lease_state")?;
        let value = serde_json::to_value(&top).map_err(|_| Error("invalid_lease_state"))?;
        let state: State =
            serde_json::from_value(value).map_err(|_| Error("invalid_lease_state"))?;
        check(state.schema == 1, "invalid_lease_state")?;
        state.audit()?;
        Ok(state)
    }
    /// Publish `bytes` as the whole next snapshot: one temporary file, then
    /// a rename, so a crash leaves either the old or the new complete state.
    /// An unreadable snapshot refuses every later operation.
    fn publish(&self, bytes: &[u8]) -> Result<()> {
        let tmp = CString::new(format!(".{}.tmp", id())).map_err(|_| Error("io_error"))?;
        let result = (|| -> Result<()> {
            let file = self
                .dir
                .open(&tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)?;
            (&file).write_all(bytes)?;
            drop(file);
            let renamed = unsafe {
                libc::renameat(
                    self.dir.file.as_raw_fd(),
                    tmp.as_ptr(),
                    self.dir.file.as_raw_fd(),
                    STATE_FILE.as_ptr(),
                )
            };
            if renamed != 0 {
                return Err(io::Error::last_os_error().into());
            }
            Ok(())
        })();
        if result.is_err() {
            // SAFETY: both strings are NUL-terminated and live for the call.
            unsafe {
                libc::unlinkat(self.dir.file.as_raw_fd(), tmp.as_ptr(), 0);
            }
        }
        result
    }
    /// Run `op` under the lock against the on-disk state, expiring overdue
    /// leases first and persisting whatever changed. `headroom` is the space
    /// a state-growing operation must leave below the size ceiling for the
    /// lifecycle stamps that follow its grant.
    fn with<T>(
        &self,
        headroom: usize,
        op: impl FnOnce(&mut State, DateTime<Utc>) -> Result<T>,
    ) -> Result<T> {
        let _lock = StateLock(self.lock_file()?);
        _lock.0.lock()?;
        self.dir.recheck()?;
        let mut state = self.load()?;
        let at = Utc::now();
        state.sweep(at)?;
        let value = op(&mut state, at)?;
        if state.dirty {
            let bytes = serde_json::to_vec(&state)?;
            // A state-growing op must leave its `headroom` strictly below the
            // ceiling: at the exact boundary its own grant or renewal would
            // consume the space its lifecycle stamp needs, and
            // `verify`/`release`/`revoke` would deadlock. The lifecycle ops
            // themselves (headroom 0) may fill the ceiling to the byte.
            let ceiling = if headroom == 0 {
                MAX_STATE_BYTES + 1
            } else {
                MAX_STATE_BYTES - headroom
            };
            check(bytes.len() < ceiling, "lease_state_too_large")?;
            self.publish(&bytes)?;
        }
        Ok(value)
    }

    /// Grant the exclusive lease on one resource, whatever its type. A live
    /// lease on the same `resource_id` is `resource_busy`; a reused
    /// `idempotency_key` returns the original grant or reports
    /// `idempotency_conflict`.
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
        self.with(STATE_HEADROOM, |state, at| {
            if let Some(b) = state.idempotency.get(r.idempotency_key) {
                // A bound key is never a new grant: the parameters must be the
                // ones it was bound with, the lease must still be live, and it
                // must still be at the generation the key was bound at.
                check(
                    b.grant && b.fingerprint == fingerprint,
                    "idempotency_conflict",
                )?;
                let lease = state
                    .leases
                    .get(&b.lease_id)
                    .ok_or(Error("invalid_lease_state"))?;
                check(lease.live(at)?, "lease_not_active")?;
                check(b.generation == lease.generation, "stale_generation")?;
                return Ok(lease.clone());
            }
            let anchor = state.resources.entry(r.resource_id.into()).or_default();
            check(anchor.lease_id.is_none(), "resource_busy")?;
            // Every grant and every renewal advances the one counter of the
            // resource; it backs both fields and never wraps.
            let generation = next_generation(anchor.generation)?;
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
                keys: vec![r.idempotency_key.into()],
                prior_token: None,
            };
            anchor.generation = generation;
            anchor.lease_id = Some(lease.lease_id.clone());
            state.idempotency.insert(
                r.idempotency_key.into(),
                Binding {
                    fingerprint,
                    lease_id: lease.lease_id.clone(),
                    generation,
                    ttl_seconds: r.ttl_seconds,
                    grant: true,
                },
            );
            state.leases.insert(lease.lease_id.clone(), lease.clone());
            state.dirty = true;
            Ok(lease)
        })
    }
    /// A terminated lease keeps only the token its holder presented before the
    /// terminal transition; the advanced token belongs to the record, not to
    /// the holder, so a later replay with it is stale.
    fn holder<'a>(state: &'a State, lease_id: &str, fencing_token: u64) -> Result<&'a Lease> {
        let lease = state
            .leases
            .get(lease_id)
            .ok_or(Error("stale_generation"))?;
        let held = match lease.prior_token {
            Some(prior) => prior == fencing_token,
            None => lease.fencing_token == fencing_token,
        };
        check(held, "stale_generation")?;
        Ok(lease)
    }
    /// End a live lease, advancing the resource and the record by one
    /// generation so the lifecycle receipt is a new event for a consumer that
    /// tracks the highest anchor it has seen. At the contract ceiling the
    /// record keeps its token: no higher generation exists.
    fn terminate(
        state: &mut State,
        lease_id: &str,
        at: DateTime<Utc>,
        revoked: bool,
    ) -> Result<Lease> {
        let resource_id = state
            .leases
            .get(lease_id)
            .ok_or(Error("unknown_lease"))?
            .scope
            .resource_id
            .clone();
        let anchor = state
            .resources
            .get_mut(&resource_id)
            .ok_or(Error("invalid_lease_state"))?;
        let advanced = if anchor.generation < MAX_GENERATION {
            anchor.generation += 1;
            anchor.generation
        } else {
            anchor.generation
        };
        anchor.lease_id = None;
        let lease = state
            .leases
            .get_mut(lease_id)
            .ok_or(Error("unknown_lease"))?;
        let prior = lease.fencing_token;
        // The lifecycle receipt is a new event with its own idempotency key,
        // as the frozen `positive-released` fixture shows: a consumer that
        // records every key it accepts would otherwise see the advanced
        // generation under an already recorded key and call it a conflict.
        let suffix = if revoked { "revoked" } else { "released" };
        let mut key = format!("{}-{suffix}", lease.idempotency_key);
        key.truncate(128);
        check(
            !state.idempotency.contains_key(&key),
            "idempotency_conflict",
        )?;
        let fingerprint = renewal_fingerprint(lease_id, lease.ttl_seconds)?;
        lease.state = if revoked {
            LeaseState::Revoked
        } else {
            LeaseState::Released
        };
        if revoked {
            lease.revoked_at = Some(stamp(at));
        } else {
            lease.released_at = Some(stamp(at));
        }
        lease.prior_token = Some(prior);
        lease.generation = advanced;
        lease.fencing_token = advanced;
        lease.idempotency_key = key.clone();
        lease.keys.push(key.clone());
        state.idempotency.insert(
            key,
            Binding {
                fingerprint,
                lease_id: lease_id.into(),
                generation: advanced,
                ttl_seconds: lease.ttl_seconds,
                grant: false,
            },
        );
        Ok(lease.clone())
    }
    /// Confirm the holder still owns a live lease. This is a read of the
    /// current record, not a new lifecycle event: it replays the receipt the
    /// holder already has, so a consumer must not advance its anchors on it.
    pub fn verify(&self, lease_id: &str, fencing_token: u64) -> Result<Lease> {
        self.with(0, |state, at| {
            let lease = Self::holder(state, lease_id, fencing_token)?;
            check(lease.live(at)?, "lease_not_active")?;
            Ok(lease.clone())
        })
    }
    /// Release the resource. Repeating a release of the same `(lease_id,
    /// fencing_token)` is idempotent until a later lease has taken the
    /// resource; from then on the old holder is `stale_generation`.
    pub fn release(&self, lease_id: &str, fencing_token: u64) -> Result<Lease> {
        self.with(0, |state, at| {
            let lease = Self::holder(state, lease_id, fencing_token)?;
            let resource_id = lease.scope.resource_id.clone();
            if lease.state == LeaseState::Released {
                let taken = state
                    .resources
                    .get(&resource_id)
                    .is_none_or(|a| a.generation > lease.generation);
                check(!taken, "stale_generation")?;
                return Ok(lease.clone());
            }
            check(lease.live(at)?, "lease_not_active")?;
            let released = Self::terminate(state, lease_id, at, false)?;
            state.dirty = true;
            Ok(released)
        })
    }
    /// Extend a live lease; `ttl_seconds` is the new total lifetime since
    /// acquisition and must exceed the current one. Only the holder may
    /// renew. The renewal is a new grant under the contract: it advances
    /// `generation` and `fencing_token` of the same `lease_id` and binds
    /// `idempotency_key`, a key no earlier grant or renewal used. Earlier
    /// keys stay bound to the lease for good.
    pub fn renew(
        &self,
        lease_id: &str,
        fencing_token: u64,
        ttl_seconds: u64,
        idempotency_key: &str,
    ) -> Result<Lease> {
        check(
            (MIN_TTL_SECONDS..=MAX_TTL_SECONDS).contains(&ttl_seconds),
            "invalid_ttl",
        )?;
        check(
            valid_idempotency_key(idempotency_key),
            "invalid_idempotency_key",
        )?;
        let fingerprint = renewal_fingerprint(lease_id, ttl_seconds)?;
        self.with(STATE_HEADROOM, |state, at| {
            // A replay returns the original renewal whatever token it names;
            // the same key with other parameters is always a conflict.
            if let Some(b) = state.idempotency.get(idempotency_key) {
                // A bound key is never a new grant: the parameters must be the
                // ones it was bound with, the lease must still be live, and it
                // must still be at the generation the key was bound at.
                check(b.fingerprint == fingerprint, "idempotency_conflict")?;
                let lease = state
                    .leases
                    .get(&b.lease_id)
                    .ok_or(Error("invalid_lease_state"))?;
                check(lease.live(at)?, "lease_not_active")?;
                check(b.generation == lease.generation, "stale_generation")?;
                return Ok(lease.clone());
            }
            let resource_id = {
                let lease = Self::holder(state, lease_id, fencing_token)?;
                check(lease.live(at)?, "lease_not_active")?;
                check(ttl_seconds > lease.ttl_seconds, "invalid_ttl")?;
                // The new expiry is computed and bounded exactly as on load
                // and in `receipt`, before anything is written: a renewal that
                // would leave year 9999 is refused and leaves the lease alone.
                let seconds = i64::try_from(ttl_seconds).map_err(|_| Error("invalid_ttl"))?;
                let ttl = TimeDelta::try_seconds(seconds).ok_or(Error("invalid_ttl"))?;
                let end = instant(&lease.acquired_at)?
                    .checked_add_signed(ttl)
                    .ok_or(Error("invalid_lease_state"))?;
                check(
                    (MIN_YEAR..=MAX_YEAR).contains(&end.year()),
                    "invalid_lease_state",
                )?;
                instant(&stamp(end))?;
                lease.scope.resource_id.clone()
            };
            let generation = {
                let anchor = state
                    .resources
                    .get_mut(&resource_id)
                    .ok_or(Error("invalid_lease_state"))?;
                let generation = next_generation(anchor.generation)?;
                anchor.generation = generation;
                generation
            };
            let lease = state
                .leases
                .get_mut(lease_id)
                .ok_or(Error("stale_generation"))?;
            lease.ttl_seconds = ttl_seconds;
            lease.generation = generation;
            lease.fencing_token = generation;
            lease.idempotency_key = idempotency_key.into();
            // Every earlier key stays bound: a later reuse of any of them is a
            // conflict or a stale generation, never a fresh grant.
            lease.keys.push(idempotency_key.into());
            state.idempotency.insert(
                idempotency_key.into(),
                Binding {
                    fingerprint,
                    lease_id: lease_id.into(),
                    generation,
                    ttl_seconds,
                    grant: false,
                },
            );
            state.dirty = true;
            Ok(lease.clone())
        })
    }
    /// Coordinator action: end a live lease immediately and free its resource.
    /// The holder's token is rejected from here on.
    pub fn revoke(&self, lease_id: &str) -> Result<Lease> {
        self.with(0, |state, at| {
            let lease = state.leases.get(lease_id).ok_or(Error("unknown_lease"))?;
            check(lease.live(at)?, "lease_not_active")?;
            let revoked = Self::terminate(state, lease_id, at, true)?;
            state.dirty = true;
            Ok(revoked)
        })
    }
    /// Read one record in any state.
    pub fn lease(&self, lease_id: &str) -> Result<Lease> {
        self.with(0, |state, _| {
            state
                .leases
                .get(lease_id)
                .cloned()
                .ok_or(Error("unknown_lease"))
        })
    }
    /// The live holder of a resource, whatever its type, if any.
    pub fn active(&self, resource_id: &str) -> Result<Option<Lease>> {
        identifier(resource_id, "invalid_resource_id")?;
        self.with(0, |state, _| {
            let id = state
                .resources
                .get(resource_id)
                .and_then(|a| a.lease_id.as_deref());
            Ok(id.and_then(|id| state.leases.get(id).cloned()))
        })
    }
}
/// The next generation of a resource: strictly above `current`, never
/// past the contract ceiling, never wrapped to zero.
fn next_generation(current: u64) -> Result<u64> {
    check(current < MAX_GENERATION, "fencing_exhausted")?;
    Ok(current + 1)
}
/// Contract identifier: `^[a-z][a-z0-9._-]*$`, 2..=64. The charset admits no
/// slash, so neither absolute paths nor `..` traversal can be expressed.
/// A receipt field: an identifier that also carries no path or credential.
fn receipt_identifier(text: &str) -> Result<()> {
    identifier(text, "invalid_receipt_context")?;
    check(!leak(text), "invalid_receipt_context")
}
/// Contract `idempotency_key`: 8..=128, `^[a-z0-9][a-z0-9._:-]*$`.
fn valid_idempotency_key(key: &str) -> bool {
    (8..=128).contains(&key.len())
        && key.starts_with(|c: char| c.is_ascii_lowercase() || c.is_ascii_digit())
        && key
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || "._:-".contains(c))
}
/// The contract `safe_text` anti-leak patterns and a little more: absolute,
/// home and UNC paths, `file:` URLs, Windows drives, the credential words and
/// every credential prefix the frozen schema names. The prefixes are matched
/// with a shorter minimum length than the schema, so a truncated secret in a
/// reason or an identifier is refused too.
fn leak(text: &str) -> bool {
    sensitive(text)
        || text.contains("~/")
        || text.contains("file://")
        || text.contains("\\\\")
        || text.starts_with('/')
        || [
            "/Users/",
            "/users/",
            "/home/",
            "/private/",
            "/var/",
            "/tmp/",
            "/opt/",
            "/etc/",
            "/Volumes/",
            "/volumes/",
        ]
        .iter()
        .any(|p| text.contains(p))
        || {
            let lower = text.to_ascii_lowercase();
            [
                "apikey",
                "api-key",
                "api_key",
                "token",
                "secret",
                "password",
                "passwd",
                "credential",
                "bearer",
                "authorization",
                "private key",
            ]
            .iter()
            .any(|w| lower.contains(w))
        }
        || windows_drive(text)
        || credential_token(text)
}
/// A drive letter followed by a separator, as in `C:\build` or `C:/build`.
fn windows_drive(text: &str) -> bool {
    let bytes = text.as_bytes();
    (0..bytes.len().saturating_sub(1)).any(|at| {
        bytes[at].is_ascii_alphabetic()
            && bytes[at + 1] == b':'
            && matches!(bytes.get(at + 2), Some(b'\\' | b'/'))
    })
}
/// Credential-shaped tokens exactly where the frozen `safe_text` pattern
/// places them: at the start or after a character that is not part of an
/// identifier (`[A-Za-z0-9_-]`). This keeps an ordinary word like
/// `task-synthetic-0001` from matching the `sk-` prefix inside `task-`.
fn credential_token(text: &str) -> bool {
    let bytes = text.as_bytes();
    let bounded = |at: usize| {
        at == 0 || !matches!(bytes[at - 1], b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'_' | b'-')
    };
    let at = |needle: &str| -> bool { text.match_indices(needle).any(|(idx, _)| bounded(idx)) };
    let tail = |needle: &str, n: usize, ok: &dyn Fn(u8) -> bool| -> bool {
        text.match_indices(needle).any(|(idx, _)| {
            bounded(idx)
                && bytes
                    .get(idx + needle.len()..idx + needle.len() + n)
                    .is_some_and(|s| s.len() == n && s.iter().all(|b| ok(*b)))
        })
    };
    let alnum = |b: u8| b.is_ascii_alphanumeric();
    // Six characters instead of the schema's eight: a shorter run of the same
    // shape is still a secret, and nothing legitimate starts this way.
    at("passwd=")
        || text.contains("PRIVATE KEY")
        || tail("sk-", 6, &alnum)
        || tail("ghp_", 6, &alnum)
        || tail("ghp-", 6, &alnum)
        || tail("xoxb-", 6, &|b: u8| alnum(b) || b == b'-')
        || tail("AKIA", 6, &|b: u8| {
            b.is_ascii_uppercase() || b.is_ascii_digit()
        })
}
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
    (1..=200).contains(&text.chars().count())
        && !text.contains(['/', '\\'])
        && !text.chars().any(char::is_control)
        && !leak(text)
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
/// A parsed instant. Any illegal RFC 3339 value, and any year outside
/// `1..=9999` (which the contract rejects), is refused.
fn instant(text: &str) -> Result<DateTime<Utc>> {
    let at = DateTime::parse_from_rfc3339(text)
        .map(|t| t.with_timezone(&Utc))
        .map_err(|_| Error("invalid_lease_state"))?;
    check(
        (MIN_YEAR..=MAX_YEAR).contains(&at.year()),
        "invalid_lease_state",
    )?;
    Ok(at)
}
fn stamp(at: DateTime<Utc>) -> String {
    at.to_rfc3339_opts(SecondsFormat::Millis, true)
}
