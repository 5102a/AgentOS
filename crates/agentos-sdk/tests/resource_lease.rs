//! Lease drills use only the public SDK an embedding application can import.
//! Every case keeps its state in a fresh private temporary directory.
use agentos_sdk::{
    AgentOs, AgentSession, Scope,
    lease::{
        CONTRACT, Correlation, GRANTS_SDK_PERMISSION, Lease, LeaseRegistry, LeaseRequest,
        LeaseState, MAX_ACTIVE_GENERATION, MAX_GENERATION, MAX_TTL_SECONDS, Provenance,
        ReceiptContext, ResourceType,
    },
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    path::Path,
    process::Command,
    sync::{Arc, Barrier, mpsc},
    thread,
    time::Duration,
};
use tempfile::TempDir;

struct Case {
    _base: TempDir,
    registry: Arc<LeaseRegistry>,
}
impl Case {
    fn new() -> Self {
        let base = tempfile::tempdir().unwrap();
        let registry = LeaseRegistry::open(base.path().join("leases")).unwrap();
        Self {
            _base: base,
            registry: Arc::new(registry),
        }
    }
}
fn request<'a>(holder: &'a str, key: &'a str, ttl: u64) -> LeaseRequest<'a> {
    LeaseRequest {
        holder,
        resource_type: ResourceType::LocalBuildSlot,
        resource_id: "slot-build-01",
        ttl_seconds: ttl,
        idempotency_key: key,
        decision_receipt_id: "rcpt-decision-0001",
        reason: None,
    }
}
fn code<T>(result: agentos_sdk::Result<T>, expected: &str) {
    match result {
        Ok(_) => panic!("expected {expected}"),
        Err(e) => assert_eq!(e.0, expected),
    }
}
fn context(sequence: u32) -> ReceiptContext {
    let linked = sequence >= 2;
    ReceiptContext {
        receipt_id: format!("rcpt-lease-{sequence:04}"),
        correlation: Correlation {
            project_id: "proj-synthetic-alpha".into(),
            run_id: "run-synthetic-0001".into(),
            task_id: "task-synthetic-0001".into(),
            dispatch_id: "dispatch-synthetic-0001".into(),
            sequence,
            parent_receipt_id: linked.then(|| format!("rcpt-lease-{:04}", sequence - 1)),
            parent_digest: linked.then(|| {
                "sha256:2222222222222222222222222222222222222222222222222222222222222222".into()
            }),
        },
        provenance: Provenance {
            tier: "broker".into(),
            issuer: "issuer-synthetic-0001".into(),
            policy_ref: None,
            broker_id: Some("broker-synthetic-0001".into()),
            broker_digest: Some(
                "sha256:1111111111111111111111111111111111111111111111111111111111111111".into(),
            ),
        },
    }
}
fn rfc3339(text: &str) -> chrono::DateTime<chrono::Utc> {
    chrono::DateTime::parse_from_rfc3339(text).unwrap().into()
}

#[test]
fn one_hundred_contenders_never_share_an_exclusive_resource() {
    const CONTENDERS: usize = 100;
    const TURNS: usize = 3;
    let c = Case::new();
    let start = Arc::new(Barrier::new(CONTENDERS + 1));
    let (tx, rx) = mpsc::channel();
    let workers: Vec<_> =
        (0..CONTENDERS)
            .map(|n| {
                let tx = tx.clone();
                let start = Arc::clone(&start);
                let registry = Arc::clone(&c.registry);
                thread::spawn(move || {
                    start.wait();
                    for turn in 0..TURNS {
                        let key = format!("idem-{n:03}-{turn}");
                        // Busy answers are the proof that the slot was taken.
                        let lease = loop {
                            match registry.acquire(&request(&format!("holder-{n:03}"), &key, 60)) {
                                Ok(lease) => break lease,
                                Err(e) if e.0 == "resource_busy" => {
                                    thread::sleep(Duration::from_millis(1 + n as u64 % 3))
                                }
                                Err(e) => panic!("unexpected {e}"),
                            }
                        };
                        // While holding, the registry must name exactly this lease.
                        let holder = registry.active("slot-build-01").unwrap().unwrap();
                        assert_eq!(holder, lease);
                        assert_eq!(
                            registry
                                .verify(&lease.lease_id, lease.fencing_token)
                                .unwrap(),
                            lease
                        );
                        assert!(!lease.grants_sdk_permission());
                        thread::sleep(Duration::from_millis(2));
                        let released = registry
                            .release(&lease.lease_id, lease.fencing_token)
                            .unwrap();
                        assert_eq!(released.state, LeaseState::Released);
                        assert!(registry
                        .active("slot-build-01")
                        .is_ok_and(|h| h.is_none() || h.unwrap().lease_id != lease.lease_id));
                        tx.send((lease.lease_id, lease.fencing_token, lease.generation))
                            .unwrap();
                    }
                })
            })
            .collect();
    drop(tx);
    start.wait();
    let granted: Vec<_> = rx.iter().collect();
    for w in workers {
        w.join().unwrap();
    }
    // Every grant is distinct, and every grant and terminal transition takes
    // the next generation of the one counter, so the grants are the odd ones.
    let total = CONTENDERS * TURNS;
    let mut tokens: Vec<_> = granted.iter().map(|g| g.1).collect();
    tokens.sort_unstable();
    assert_eq!(
        tokens,
        (1..=total as u64).map(|n| 2 * n - 1).collect::<Vec<_>>()
    );
    assert!(granted.iter().all(|g| g.1 == g.2));
    let ids: std::collections::BTreeSet<_> = granted.iter().map(|g| g.0.as_str()).collect();
    assert_eq!(ids.len(), total);
    assert!(c.registry.active("slot-build-01").unwrap().is_none());
    // The same resource id under another type continues the same counter.
    let sim = c
        .registry
        .acquire(&LeaseRequest {
            resource_type: ResourceType::LocalSimulator,
            resource_id: "slot-build-01",
            ..request("holder-sim", "idem-simulator-01", 60)
        })
        .unwrap();
    assert_eq!((sim.fencing_token, sim.generation), (601, 601));
}

#[test]
fn release_is_idempotent_and_a_stale_holder_cannot_touch_the_new_lease() {
    let c = Case::new();
    let r = &c.registry;
    let first = r
        .acquire(&request("holder-a", "idem-first-0001", 60))
        .unwrap();
    assert_eq!(
        (first.fencing_token, first.generation, first.state),
        (1, 1, LeaseState::Active)
    );
    let released = r.release(&first.lease_id, first.fencing_token).unwrap();
    assert_eq!(
        (released.state, released.released_at.is_some()),
        (LeaseState::Released, true)
    );
    // Repeating the same release is idempotent.
    assert_eq!(
        r.release(&first.lease_id, first.fencing_token).unwrap(),
        released
    );
    code(
        r.release(&first.lease_id, first.fencing_token + 1),
        "stale_generation",
    );
    code(
        r.release("lease-unknown", first.fencing_token),
        "stale_generation",
    );
    assert!(r.active("slot-build-01").unwrap().is_none());

    let second = r
        .acquire(&request("holder-b", "idem-second-0002", 60))
        .unwrap();
    assert_eq!((second.fencing_token, second.generation), (3, 3));
    // The old holder replays release, verify and renew with its own and with
    // guessed tokens: the new lease is untouched every time.
    for token in [first.fencing_token, second.fencing_token, 0, u64::MAX] {
        let before = r.lease(&second.lease_id).unwrap();
        // The takeover ended the idempotent replay of the first release, and
        // it outranks every other answer for the dead record.
        code(r.release(&first.lease_id, token), "stale_generation");
        code(r.verify(&first.lease_id, token), "stale_generation");
        code(
            r.renew(&first.lease_id, token, 120, "idem-renew-reject-0001"),
            "stale_generation",
        );
        assert_eq!(r.lease(&second.lease_id).unwrap(), before);
        assert_eq!(r.active("slot-build-01").unwrap(), Some(second.clone()));
    }
    assert_eq!(
        r.verify(&second.lease_id, second.fencing_token).unwrap(),
        second
    );
    // The second holder cannot release with the first holder's token either.
    code(
        r.release(&second.lease_id, first.fencing_token),
        "stale_generation",
    );
    code(
        r.renew(
            &second.lease_id,
            first.fencing_token,
            120,
            "idem-renew-reject-0001",
        ),
        "stale_generation",
    );
    assert_eq!(
        r.release(&second.lease_id, second.fencing_token)
            .unwrap()
            .state,
        LeaseState::Released
    );
}

#[test]
fn an_expired_lease_is_reclaimed_by_a_higher_generation() {
    let c = Case::new();
    let r = &c.registry;
    let old = r
        .acquire(&request("holder-old", "idem-expired-0001", 1))
        .unwrap();
    assert_eq!(old.ttl_seconds, 1);
    // One second of real time is the smallest TTL the contract allows.
    thread::sleep(Duration::from_millis(1300));
    assert!(old.expires_at().unwrap() < chrono::Utc::now());
    code(
        r.verify(&old.lease_id, old.fencing_token),
        "lease_not_active",
    );
    code(
        r.renew(
            &old.lease_id,
            old.fencing_token,
            60,
            "idem-renew-reject-0001",
        ),
        "lease_not_active",
    );
    code(
        r.release(&old.lease_id, old.fencing_token),
        "lease_not_active",
    );
    let expired = r.lease(&old.lease_id).unwrap();
    assert_eq!(
        (expired.state, expired.released_at, expired.revoked_at),
        (LeaseState::Expired, None, None)
    );
    // The expired grant cannot be replayed through its idempotency key.
    code(
        r.acquire(&request("holder-old", "idem-expired-0001", 1)),
        "lease_not_active",
    );
    assert!(r.active("slot-build-01").unwrap().is_none());

    let new = r
        .acquire(&request("holder-new", "idem-reclaimed-0002", 60))
        .unwrap();
    assert_eq!((new.fencing_token, new.generation), (2, 2));
    assert_ne!(new.lease_id, old.lease_id);
    // The takeover outranks every other answer for a dead record, including
    // the replay of the expired grant key.
    code(
        r.acquire(&request("holder-old", "idem-expired-0001", 1)),
        "stale_generation",
    );
    for token in [old.fencing_token, new.fencing_token] {
        code(r.verify(&old.lease_id, token), "stale_generation");
        code(r.release(&old.lease_id, token), "stale_generation");
        code(r.revoke(&old.lease_id), "stale_generation");
        code(
            r.renew(&old.lease_id, token, 120, "idem-renew-reject-0001"),
            "stale_generation",
        );
        assert_eq!(r.active("slot-build-01").unwrap(), Some(new.clone()));
    }
    assert_eq!(r.verify(&new.lease_id, new.fencing_token).unwrap(), new);
}

#[test]
fn revoke_ends_the_lease_at_once_and_rejects_every_replay() {
    let c = Case::new();
    let r = &c.registry;
    let first = r
        .acquire(&request("holder-a", "idem-revoked-0001", 3600))
        .unwrap();
    let revoked = r.revoke(&first.lease_id).unwrap();
    assert_eq!(revoked.state, LeaseState::Revoked);
    assert!(revoked.revoked_at.is_some() && revoked.released_at.is_none());
    assert!(rfc3339(revoked.revoked_at.as_deref().unwrap()) >= rfc3339(&revoked.acquired_at));
    code(r.revoke(&first.lease_id), "lease_not_active");
    code(r.revoke("lease-unknown"), "unknown_lease");
    assert!(r.active("slot-build-01").unwrap().is_none());
    code(
        r.verify(&first.lease_id, first.fencing_token),
        "lease_not_active",
    );
    code(
        r.renew(
            &first.lease_id,
            first.fencing_token,
            7200,
            "idem-renew-reject-0001",
        ),
        "lease_not_active",
    );
    code(
        r.release(&first.lease_id, first.fencing_token),
        "lease_not_active",
    );
    code(
        r.acquire(&request("holder-a", "idem-revoked-0001", 3600)),
        "lease_not_active",
    );

    let second = r
        .acquire(&request("holder-b", "idem-after-revoke-0002", 3600))
        .unwrap();
    assert_eq!(second.generation, 3);
    // The takeover turns the replay of the revoked grant key stale too.
    code(
        r.acquire(&request("holder-a", "idem-revoked-0001", 3600)),
        "stale_generation",
    );
    assert_eq!(
        r.verify(&second.lease_id, second.fencing_token).unwrap(),
        second
    );
    code(
        r.verify(&first.lease_id, second.fencing_token),
        "stale_generation",
    );
    code(
        r.release(&first.lease_id, second.fencing_token),
        "stale_generation",
    );
    code(
        r.renew(
            &first.lease_id,
            second.fencing_token,
            7200,
            "idem-renew-reject-0001",
        ),
        "stale_generation",
    );
    assert_eq!(r.lease(&first.lease_id).unwrap(), revoked);
    assert_eq!(r.active("slot-build-01").unwrap(), Some(second.clone()));
    assert_eq!(
        r.revoke(&second.lease_id).unwrap().state,
        LeaseState::Revoked
    );
    assert_eq!(
        r.acquire(&request("holder-c", "idem-after-revoke-0003", 3600))
            .unwrap()
            .generation,
        5
    );
}

#[test]
fn only_the_holder_extends_a_live_lease_within_the_ttl_bound() {
    let c = Case::new();
    let r = &c.registry;
    let lease = r
        .acquire(&request("holder-a", "idem-renew-00001", 60))
        .unwrap();
    let renew = |token, ttl, key: &str| r.renew(&lease.lease_id, token, ttl, key);
    code(
        renew(lease.fencing_token, 0, "idem-renew-valid-0002"),
        "invalid_ttl",
    );
    code(
        renew(
            lease.fencing_token,
            MAX_TTL_SECONDS + 1,
            "idem-renew-valid-0002",
        ),
        "invalid_ttl",
    );
    code(
        renew(lease.fencing_token, 60, "idem-renew-valid-0002"),
        "invalid_ttl",
    );
    code(
        renew(lease.fencing_token, 30, "idem-renew-valid-0002"),
        "invalid_ttl",
    );
    code(
        renew(lease.fencing_token - 1, 120, "idem-renew-valid-0002"),
        "stale_generation",
    );
    code(
        renew(lease.fencing_token, 120, "bad key"),
        "invalid_idempotency_key",
    );
    // The grant's own key is bound to the grant's parameters, not to a renewal.
    code(
        renew(lease.fencing_token, 120, &lease.idempotency_key),
        "idempotency_conflict",
    );
    // A renewal is a new generation of the same lease under a fresh key.
    let renewed = renew(lease.fencing_token, 120, "idem-renew-valid-0002").unwrap();
    assert_eq!(
        (
            renewed.ttl_seconds,
            renewed.fencing_token,
            renewed.generation,
            renewed.state
        ),
        (120, 2, 2, LeaseState::Active)
    );
    assert_eq!(renewed.lease_id, lease.lease_id);
    assert_eq!(renewed.idempotency_key, "idem-renew-valid-0002");
    assert_eq!(renewed.acquired_at, lease.acquired_at);
    assert_eq!(
        rfc3339(&renewed.acquired_at) + chrono::Duration::seconds(120),
        renewed.expires_at().unwrap()
    );
    // Repeating the renewal is idempotent; the old token is stale.
    assert_eq!(
        renew(lease.fencing_token, 120, "idem-renew-valid-0002").unwrap(),
        renewed
    );
    code(
        r.verify(&lease.lease_id, lease.fencing_token),
        "stale_generation",
    );
    code(
        renew(lease.fencing_token, 180, "idem-renew-valid-0003"),
        "stale_generation",
    );
    // The same renewal key with other parameters conflicts.
    code(
        renew(renewed.fencing_token, 180, "idem-renew-valid-0002"),
        "idempotency_conflict",
    );
    let longest = renew(
        renewed.fencing_token,
        MAX_TTL_SECONDS,
        "idem-renew-valid-0003",
    )
    .unwrap();
    assert_eq!(
        (longest.ttl_seconds, longest.generation),
        (MAX_TTL_SECONDS, 3)
    );
    assert_eq!(
        r.verify(&lease.lease_id, longest.fencing_token).unwrap(),
        longest
    );
}

#[test]
fn an_idempotency_key_replays_its_grant_or_reports_a_conflict() {
    let c = Case::new();
    let r = &c.registry;
    let lease = r
        .acquire(&request("holder-a", "idem-replay-0001", 60))
        .unwrap();
    for _ in 0..3 {
        assert_eq!(
            r.acquire(&request("holder-a", "idem-replay-0001", 60))
                .unwrap(),
            lease
        );
    }
    assert_eq!(r.active("slot-build-01").unwrap(), Some(lease.clone()));
    for other in [
        request("holder-b", "idem-replay-0001", 60),
        request("holder-a", "idem-replay-0001", 61),
        LeaseRequest {
            resource_id: "slot-build-02",
            ..request("holder-a", "idem-replay-0001", 60)
        },
        LeaseRequest {
            decision_receipt_id: "rcpt-decision-0002",
            ..request("holder-a", "idem-replay-0001", 60)
        },
        LeaseRequest {
            reason: Some("why not"),
            ..request("holder-a", "idem-replay-0001", 60)
        },
        LeaseRequest {
            resource_type: ResourceType::LocalDevice,
            ..request("holder-a", "idem-replay-0001", 60)
        },
    ] {
        code(r.acquire(&other), "idempotency_conflict");
        assert_eq!(r.active("slot-build-01").unwrap(), Some(lease.clone()));
        assert_eq!(r.lease(&lease.lease_id).unwrap(), lease);
    }
    // The key stays bound to its grant once the grant is gone.
    r.release(&lease.lease_id, lease.fencing_token).unwrap();
    code(
        r.acquire(&request("holder-a", "idem-replay-0001", 60)),
        "lease_not_active",
    );
    code(
        r.acquire(&request("holder-a", "idem-replay-0001", 61)),
        "idempotency_conflict",
    );
    // Keys are per registry: a fresh registry knows nothing about them.
    let other_dir = tempfile::tempdir().unwrap();
    let fresh = LeaseRegistry::open(other_dir.path().join("leases")).unwrap();
    assert_ne!(
        fresh
            .acquire(&request("holder-a", "idem-replay-0001", 60))
            .unwrap()
            .lease_id,
        lease.lease_id
    );
}

#[test]
fn invalid_requests_never_reach_the_state_machine() {
    let c = Case::new();
    let r = &c.registry;
    for ttl in [0, MAX_TTL_SECONDS + 1, u64::MAX] {
        code(
            r.acquire(&request("holder-a", "idem-invalid-ttl-0001", ttl)),
            "invalid_ttl",
        );
    }
    for resource_id in [
        "/Users/someone/slot",
        "../slot",
        "slot/../other",
        "slot/other",
        "a",
        "",
        "Slot",
        "1slot",
        "slot x",
        "slot\n",
        "-slot",
        &"s".repeat(65),
    ] {
        let req = LeaseRequest {
            resource_id,
            ..request("holder-a", "idem-invalid-id-0001", 60)
        };
        code(r.acquire(&req), "invalid_resource_id");
        code(r.active(resource_id), "invalid_resource_id");
    }
    for holder in ["", "/Users/someone", "Holder", "x"] {
        code(
            r.acquire(&request(holder, "idem-invalid-holder-0001", 60)),
            "invalid_holder",
        );
    }
    for key in [
        "",
        "short",
        "Short-key",
        "idem key",
        "idem/key",
        &"k".repeat(129),
        "-leading",
    ] {
        code(
            r.acquire(&request("holder-a", key, 60)),
            "invalid_idempotency_key",
        );
    }
    for reason in [
        "/tmp/build",
        "~/build",
        "C:\\build",
        "sk-abcdefghijkl",
        "bearer xyz",
        "",
    ] {
        let req = LeaseRequest {
            reason: Some(reason),
            ..request("holder-a", "idem-invalid-reason-0001", 60)
        };
        code(r.acquire(&req), "invalid_reason");
    }
    code(
        r.acquire(&LeaseRequest {
            decision_receipt_id: "bad id",
            ..request("holder-a", "idem-invalid-dr-0001", 60)
        }),
        "invalid_decision_receipt_id",
    );
    for text in ["s3_bucket", "", "local_build_slot "] {
        assert!(ResourceType::parse(text).is_err());
    }
    for (text, kind) in [
        ("local_build_slot", ResourceType::LocalBuildSlot),
        ("local_simulator", ResourceType::LocalSimulator),
        ("local_device", ResourceType::LocalDevice),
        ("local_workspace_lock", ResourceType::LocalWorkspaceLock),
    ] {
        assert_eq!(ResourceType::parse(text).unwrap(), kind);
        assert_eq!(kind.as_str(), text);
    }
    // Nothing was granted or written by the rejected requests.
    assert!(r.active("slot-build-01").unwrap().is_none());
    assert_eq!(
        r.acquire(&request("holder-a", "idem-after-invalid-0001", 60))
            .unwrap()
            .generation,
        1
    );
}

#[test]
fn receipts_follow_the_contract_and_never_claim_sdk_permission() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    assert_eq!(dir.metadata().unwrap().permissions().mode() & 0o777, 0o700);
    let active = r
        .acquire(&request("holder-a", "idem-receipt-0001", 7200))
        .unwrap();
    let released = r.release(&active.lease_id, active.fencing_token).unwrap();
    let revoked = r
        .acquire(&LeaseRequest {
            resource_type: ResourceType::LocalWorkspaceLock,
            resource_id: "tree-main",
            reason: Some("merging quarterly work"),
            ..request("holder-b", "idem-receipt-0002", 7200)
        })
        .unwrap();
    let revoked = r.revoke(&revoked.lease_id).unwrap();
    let expired = r
        .acquire(&LeaseRequest {
            resource_type: ResourceType::LocalSimulator,
            resource_id: "sim-ios-17",
            ..request("holder-c", "idem-receipt-0003", 1)
        })
        .unwrap();
    thread::sleep(Duration::from_millis(1300));
    let expired = r.lease(&expired.lease_id).unwrap();
    assert_eq!(expired.state, LeaseState::Expired);

    for (n, lease) in [&active, &released, &revoked, &expired]
        .into_iter()
        .enumerate()
    {
        assert!(!lease.grants_sdk_permission() && !GRANTS_SDK_PERMISSION);
        let receipt = lease.receipt(&context(n as u32 + 1)).unwrap();
        assert_eq!(receipt.as_object().unwrap().len(), 11, "{receipt}");
        assert_eq!(receipt["contract"], CONTRACT);
        assert_eq!(receipt["schema_version"], "agentos.correlation/v1");
        assert_eq!(receipt["correlation"]["sequence"], n as u64 + 1);
        assert_eq!(receipt["issued_at"], lease.acquired_at);
        assert_eq!(receipt["lease"]["acquired_at"], lease.acquired_at);
        assert_eq!(receipt["lease"]["fencing_token"], lease.fencing_token);
        assert_eq!(receipt["lease"]["generation"], lease.generation);
        assert_eq!(receipt["lease"]["idempotency_key"], lease.idempotency_key);
        assert_eq!(
            receipt["lease"]["decision_receipt_id"],
            "rcpt-decision-0001"
        );
        assert_eq!(
            receipt["lease"]["scope"]["resource_id"],
            lease.scope.resource_id
        );
        assert_eq!(receipt["lease"]["scope"]["holder"], lease.scope.holder);
        assert_eq!(receipt["lease"]["scope"]["exclusive"], true);
        assert_eq!(receipt["lease"]["grants_sdk_permission"], false);
        assert_eq!(receipt["lease"].as_object().unwrap().len(), 12);
        let ttl = chrono::Duration::seconds(lease.ttl_seconds as i64);
        assert_eq!(
            rfc3339(receipt["expires_at"].as_str().unwrap()),
            rfc3339(&lease.acquired_at) + ttl
        );
        let (status, revoked_at, released_at) = match lease.state {
            LeaseState::Active => ("active", Value::Null, Value::Null),
            LeaseState::Released => ("active", Value::Null, json!(released.released_at)),
            LeaseState::Expired => ("active", Value::Null, Value::Null),
            LeaseState::Revoked => ("revoked", json!(revoked.revoked_at), Value::Null),
        };
        assert_eq!(receipt["status"], status);
        assert_eq!(receipt["revoked_at"], revoked_at);
        assert_eq!(receipt["lease"]["released_at"], released_at);
        assert_eq!(receipt["lease"]["state"], json!(lease.state));
        // The digest is the SHA-256 of the canonical form of the other fields.
        let mut body = receipt.clone();
        body.as_object_mut().unwrap().remove("digest");
        let canonical = serde_json::to_vec(&body).unwrap();
        let hash = format!("sha256:{:x}", Sha256::digest(canonical));
        assert_eq!(receipt["digest"], hash);
        // No host path of the state directory reaches the receipt.
        assert!(!body.to_string().contains(dir.to_str().unwrap()), "{body}");
    }
    // A receipt context that breaks correlation E is refused.
    let ok = context(1);
    let bad = [
        ReceiptContext {
            correlation: Correlation {
                sequence: 2,
                ..ok.correlation.clone()
            },
            ..ok.clone()
        },
        ReceiptContext {
            correlation: Correlation {
                sequence: 1,
                parent_receipt_id: Some("rcpt-lease-0000".into()),
                ..ok.correlation.clone()
            },
            ..ok.clone()
        },
        ReceiptContext {
            provenance: Provenance {
                tier: "policy".into(),
                ..ok.provenance.clone()
            },
            ..ok.clone()
        },
        ReceiptContext {
            provenance: Provenance {
                tier: "vendor".into(),
                ..ok.provenance.clone()
            },
            ..ok.clone()
        },
        ReceiptContext {
            receipt_id: "Bad id".into(),
            ..ok.clone()
        },
        ReceiptContext {
            provenance: Provenance {
                broker_digest: Some("sha256:zz".into()),
                ..ok.provenance.clone()
            },
            ..ok.clone()
        },
        ReceiptContext {
            correlation: Correlation {
                project_id: "P1".into(),
                ..ok.correlation.clone()
            },
            ..ok.clone()
        },
    ];
    for c in &bad {
        code(active.receipt(c), "invalid_receipt_context");
    }
    let policy = ReceiptContext {
        provenance: Provenance {
            tier: "policy".into(),
            policy_ref: Some("policy-build-0001".into()),
            broker_id: None,
            broker_digest: None,
            ..ok.provenance.clone()
        },
        ..ok.clone()
    };
    assert!(active.receipt(&policy).is_ok());
    // A policy receipt may not keep the broker identity it replaced.
    let policy_spoof = ReceiptContext {
        provenance: Provenance {
            broker_id: ok.provenance.broker_id.clone(),
            ..policy.provenance.clone()
        },
        ..policy.clone()
    };
    code(active.receipt(&policy_spoof), "invalid_receipt_context");
}

#[test]
fn lease_state_is_private_persistent_and_fails_closed() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let lease = {
        let r = LeaseRegistry::open(&dir).unwrap();
        let lease = r
            .acquire(&request("holder-a", "idem-persist-0001", 3600))
            .unwrap();
        assert_eq!(
            dir.join("leases.json")
                .metadata()
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
        assert_eq!(
            dir.join("leases.lock")
                .metadata()
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
        lease
    };
    // A new registry over the same directory sees the grant and its ceiling.
    let r = LeaseRegistry::open(&dir).unwrap();
    assert_eq!(
        r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
        lease
    );
    code(
        r.acquire(&request("holder-b", "idem-persist-0002", 3600)),
        "resource_busy",
    );
    assert_eq!(
        r.release(&lease.lease_id, lease.fencing_token)
            .unwrap()
            .state,
        LeaseState::Released
    );
    assert_eq!(
        r.acquire(&request("holder-b", "idem-persist-0002", 3600))
            .unwrap()
            .generation,
        3
    );
    assert_eq!(
        fs::read_dir(&dir).unwrap().count(),
        2,
        "no temporary files left behind"
    );
    // A state file edited to claim SDK permission is refused on the next open.
    let path = dir.join("leases.json");
    let text = fs::read_to_string(&path).unwrap().replace(
        "\"grants_sdk_permission\":false",
        "\"grants_sdk_permission\":true",
    );
    assert_ne!(text, fs::read_to_string(&path).unwrap());
    fs::write(&path, text).unwrap();
    code(r.active("slot-build-01"), "sdk_permission_claim");
    // Directories readable by others are not accepted as lease state.
    let shared = base.path().join("shared");
    fs::create_dir(&shared).unwrap();
    fs::set_permissions(&shared, fs::Permissions::from_mode(0o755)).unwrap();
    code(LeaseRegistry::open(&shared), "unsafe_state_directory");
    // Nested directories are created private as well.
    let nested = base.path().join("a").join("b");
    LeaseRegistry::open(&nested).unwrap();
    assert_eq!(
        nested.metadata().unwrap().permissions().mode() & 0o777,
        0o700
    );
}

fn plan_without_sample(session: &AgentSession<'_>) -> Value {
    let mut plan = session
        .plan(json!({"storage_bytes":1,"read":true,"write":["out"],"tools":["git"],"actions":["unused"]}))
        .unwrap();
    // Sampling time, the audit run id and free disk space change per call.
    let plan = plan.as_object_mut().unwrap();
    plan.remove("sampled_at");
    plan.remove("run");
    for check in plan["checks"].as_array_mut().unwrap() {
        if check["kind"] == "storage" {
            check["free_bytes"] = json!(0);
        }
    }
    Value::Object(std::mem::take(plan))
}

#[test]
fn a_lease_never_changes_the_planner_or_sdk_permissions() {
    let base = tempfile::tempdir().unwrap();
    let root = base.path().join("workspace");
    fs::create_dir_all(root.join("out")).unwrap();
    let os = AgentOs::open(base.path().join("state")).unwrap();
    os.register(
        "demo",
        &root,
        vec!["codex".into(), "otter".into()],
        vec![],
        false,
    )
    .unwrap();
    let s = os.bind(Scope::new("demo", "otter", "check").unwrap());
    let before = plan_without_sample(&s);
    let context_before = s.context().unwrap();
    assert_eq!(before["ready"], false);
    assert!(before["blockers"].as_u64().unwrap() >= 2);
    assert!(s.run("codex").is_err());
    assert!(s.put("out/item", "body", None).is_err());

    let r = LeaseRegistry::open(base.path().join("leases")).unwrap();
    for (kind, id) in [
        (ResourceType::LocalBuildSlot, "slot-build-01"),
        (ResourceType::LocalSimulator, "sim-ios-17"),
        (ResourceType::LocalDevice, "phone-test-01"),
        (ResourceType::LocalWorkspaceLock, "tree-main"),
    ] {
        let lease = r
            .acquire(&LeaseRequest {
                resource_type: kind,
                resource_id: id,
                ..request("otter", &format!("idem-planner-{id}"), 3600)
            })
            .unwrap();
        // Holding every managed local resource changes neither preflight nor permissions.
        assert_eq!(plan_without_sample(&s), before);
        let after = s.context().unwrap();
        for key in ["permissions", "network", "backend"] {
            assert_eq!(after[key], context_before[key], "{key}");
        }
        assert!(s.run("codex").is_err());
        assert!(s.put("out/item", "body", None).is_err());
        assert!(s.read("out/item").is_err());
        assert!(!lease.grants_sdk_permission());
    }
    let checks = before["checks"].as_array().unwrap();
    assert!(checks.iter().all(|c| c.get("lease").is_none()));
    assert_eq!(
        checks.iter().find(|c| c["kind"] == "host_tool").unwrap()["grants_execution"],
        false
    );
    assert!(!root.join("out/item").exists());
    assert_eq!(fs::read_dir(&root).unwrap().count(), 1);
    // The lease directory lives beside the SDK state, never inside it.
    assert!(!os.home().join("leases").exists());
}

fn typed<'a>(kind: ResourceType, id: &'a str, key: &'a str) -> LeaseRequest<'a> {
    LeaseRequest {
        resource_type: kind,
        resource_id: id,
        ..request("holder-a", key, 60)
    }
}

#[test]
fn one_resource_id_is_exclusive_whatever_its_type() {
    let c = Case::new();
    let r = &c.registry;
    let slot = r
        .acquire(&typed(
            ResourceType::LocalBuildSlot,
            "slot-a",
            "idem-cross-0001",
        ))
        .unwrap();
    // The same id under every other type is busy, not a second generation 1.
    for (kind, key) in [
        (ResourceType::LocalSimulator, "idem-cross-0002"),
        (ResourceType::LocalDevice, "idem-cross-0003"),
        (ResourceType::LocalWorkspaceLock, "idem-cross-0004"),
        (ResourceType::LocalBuildSlot, "idem-cross-0005"),
    ] {
        code(r.acquire(&typed(kind, "slot-a", key)), "resource_busy");
    }
    // Releasing is the only way on; the next grant continues the counter.
    let released = r.release(&slot.lease_id, slot.fencing_token).unwrap();
    let sim = r
        .acquire(&LeaseRequest {
            ttl_seconds: 1,
            ..typed(ResourceType::LocalSimulator, "slot-a", "idem-cross-0002")
        })
        .unwrap();
    assert_eq!((sim.fencing_token, sim.generation), (3, 3));
    assert_eq!(r.active("slot-a").unwrap(), Some(sim.clone()));
    // The takeover outranks every other answer for the dead record.
    code(
        r.verify(&slot.lease_id, slot.fencing_token),
        "stale_generation",
    );
    assert_eq!(
        r.release(&slot.lease_id, slot.fencing_token).unwrap_err().0,
        "stale_generation"
    );
    assert_eq!(r.lease(&slot.lease_id).unwrap(), released);
    // An expired lease of one type frees the id for every type.
    thread::sleep(Duration::from_millis(1300));
    code(
        r.verify(&sim.lease_id, sim.fencing_token),
        "lease_not_active",
    );
    let device = r
        .acquire(&LeaseRequest {
            resource_type: ResourceType::LocalDevice,
            resource_id: "slot-a",
            ..request("holder-b", "idem-cross-0006", 60)
        })
        .unwrap();
    assert_eq!(device.generation, 4);
    // Different ids never contend.
    let other = r
        .acquire(&typed(
            ResourceType::LocalDevice,
            "slot-b",
            "idem-cross-0007",
        ))
        .unwrap();
    assert_eq!(other.generation, 1);
}

#[test]
fn an_old_release_is_stale_once_a_later_lease_took_the_resource() {
    let c = Case::new();
    let r = &c.registry;
    let first = r
        .acquire(&request("holder-a", "idem-takeover-0001", 60))
        .unwrap();
    let released = r.release(&first.lease_id, first.fencing_token).unwrap();
    // Before any takeover the release replays its own record.
    assert_eq!(
        r.release(&first.lease_id, first.fencing_token).unwrap(),
        released
    );
    let second = r
        .acquire(&request("holder-b", "idem-takeover-0002", 60))
        .unwrap();
    // A live takeover already ends the replay.
    code(
        r.release(&first.lease_id, first.fencing_token),
        "stale_generation",
    );
    r.release(&second.lease_id, second.fencing_token).unwrap();
    code(
        r.release(&first.lease_id, first.fencing_token),
        "stale_generation",
    );
    assert_eq!(r.lease(&first.lease_id).unwrap(), released);
    // The same after a revocation and a renewal.
    let third = r
        .acquire(&request("holder-c", "idem-takeover-0003", 60))
        .unwrap();
    let renewed = r
        .renew(
            &third.lease_id,
            third.fencing_token,
            120,
            "idem-takeover-0004",
        )
        .unwrap();
    code(
        r.release(&third.lease_id, third.fencing_token),
        "stale_generation",
    );
    let released = r.release(&third.lease_id, renewed.fencing_token).unwrap();
    assert_eq!(
        r.release(&third.lease_id, renewed.fencing_token).unwrap(),
        released
    );
    let fourth = r
        .acquire(&request("holder-d", "idem-takeover-0005", 60))
        .unwrap();
    r.revoke(&fourth.lease_id).unwrap();
    code(
        r.release(&third.lease_id, renewed.fencing_token),
        "stale_generation",
    );
}

fn snapshot(dir: &std::path::Path) -> Value {
    serde_json::from_slice(&fs::read(dir.join("leases.json")).unwrap()).unwrap()
}
fn restore(dir: &std::path::Path, state: &Value) {
    fs::write(dir.join("leases.json"), serde_json::to_vec(state).unwrap()).unwrap();
}

#[test]
fn a_tampered_snapshot_is_refused_and_never_shows_two_holders() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-tamper-0001", 3600))
        .unwrap();
    r.acquire(&typed(
        ResourceType::LocalSimulator,
        "sim-a",
        "idem-tamper-0002",
    ))
    .unwrap();
    let good = snapshot(&dir);
    let lease_at = |state: &Value, id: &str| {
        let l = state["leases"][id].clone();
        assert!(l.is_object(), "{state}");
        l
    };
    let lease_id = &lease.lease_id;
    // Every tampering is written, refused by one operation, and leaves the
    // registry usable again once the valid snapshot is back.
    let mut cases: Vec<(&str, Value)> = vec![];
    let mut v = good.clone();
    v.as_object_mut().unwrap().remove("resources");
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["schema"] = json!(2);
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["extra"] = json!(1);
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["resources"]["slot-build-01"]["lease_id"] = json!("lease-unknown");
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["resources"]["slot-build-01"]["generation"] = json!(0);
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["idempotency"]["idem-tamper-0001"]["lease_id"] = json!("lease-unknown");
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["idempotency"]["idem-tamper-0002"]["lease_id"] = json!(lease_id);
    cases.push(("invalid_lease_state", v));
    // A second active record of the same type and id behind the anchor.
    let mut v = good.clone();
    let mut twin = lease_at(&good, lease_id);
    twin["lease_id"] = json!("lease-twin");
    v["leases"]["lease-twin"] = twin;
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["leases"][lease_id]["fencing_token"] = json!(2);
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["leases"][lease_id]["generation"] = json!(0);
    v["leases"][lease_id]["fencing_token"] = json!(0);
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["leases"][lease_id]["ttl_seconds"] = json!(i64::MAX as u64);
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["leases"][lease_id]["ttl_seconds"] = json!(u64::MAX);
    cases.push(("invalid_lease_state", v));
    let mut v = good.clone();
    v["leases"][lease_id]["ttl_seconds"] = json!(0);
    cases.push(("invalid_lease_state", v));
    // The last instant of year 9999 plus its TTL leaves the calendar.
    for (field, text) in [
        ("acquired_at", "9999-12-31T23:59:59.999Z"),
        ("acquired_at", "2027-13-45T99:99:99Z"),
        ("acquired_at", "0000-01-01T00:00:00Z"),
    ] {
        let mut v = good.clone();
        v["leases"][lease_id][field] = json!(text);
        cases.push(("invalid_lease_state", v));
    }
    for (expected, state) in &cases {
        restore(&dir, state);
        code(r.active("slot-build-01"), expected);
        code(r.verify(lease_id, lease.fencing_token), expected);
        code(
            r.acquire(&request("holder-z", "idem-tamper-9999", 60)),
            expected,
        );
        assert_eq!(
            snapshot(&dir),
            *state,
            "a refused snapshot is never rewritten"
        );
        restore(&dir, &good);
        assert_eq!(r.verify(lease_id, lease.fencing_token).unwrap(), lease);
    }
    // Duplicate keys: the last one would otherwise hide the first.
    let text = fs::read_to_string(dir.join("leases.json")).unwrap();
    let mask = text.replacen(
        "\"grants_sdk_permission\":false",
        "\"grants_sdk_permission\":true,\"grants_sdk_permission\":false",
        1,
    );
    assert_ne!(mask, text);
    fs::write(dir.join("leases.json"), &mask).unwrap();
    code(r.active("slot-build-01"), "sdk_permission_claim");
    let twin = serde_json::to_string(&lease_at(&good, lease_id)).unwrap();
    let dup = text.replacen(
        "\"leases\":{",
        &format!("\"leases\":{{\"lease-twin\":{twin},"),
        1,
    );
    fs::write(dir.join("leases.json"), &dup).unwrap();
    code(r.active("slot-build-01"), "invalid_lease_state");
    let dup = text.replacen(
        "\"idempotency\":{",
        "\"idempotency\":{\"idem-tamper-0001\":{\"fingerprint\":\"x\",\"lease_id\":\"y\"},",
        1,
    );
    fs::write(dir.join("leases.json"), &dup).unwrap();
    code(r.active("slot-build-01"), "invalid_lease_state");
    restore(&dir, &good);
    assert_eq!(
        r.release(lease_id, lease.fencing_token).unwrap().state,
        LeaseState::Released
    );
}

#[test]
fn the_last_generation_is_reserved_for_the_terminal_transition() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-ceiling-0001", 3600))
        .unwrap();
    let id = lease.lease_id.as_str();
    let key = lease.idempotency_key.clone();
    // Move the live lease onto the last generation an active lease may hold.
    let mut v = snapshot(&dir);
    v["resources"]["slot-build-01"]["generation"] = json!(MAX_ACTIVE_GENERATION);
    v["leases"][id]["generation"] = json!(MAX_ACTIVE_GENERATION);
    v["leases"][id]["fencing_token"] = json!(MAX_ACTIVE_GENERATION);
    v["idempotency"][key.as_str()]["generation"] = json!(MAX_ACTIVE_GENERATION);
    restore(&dir, &v);
    assert_eq!(
        r.verify(&lease.lease_id, MAX_ACTIVE_GENERATION)
            .unwrap()
            .generation,
        MAX_ACTIVE_GENERATION
    );
    // A live lease may not take the reserved generation, and no grant or
    // renewal can: the next one is refused and nothing is written.
    let held = snapshot(&dir);
    code(
        r.renew(
            &lease.lease_id,
            MAX_ACTIVE_GENERATION,
            7200,
            "idem-ceiling-0003",
        ),
        "fencing_exhausted",
    );
    assert_eq!(snapshot(&dir), held);
    code(
        r.release(&lease.lease_id, MAX_ACTIVE_GENERATION - 1),
        "stale_generation",
    );
    // The terminal transition always advances, so its receipt is never stale.
    let released = r.release(&lease.lease_id, MAX_ACTIVE_GENERATION).unwrap();
    assert_eq!(
        (released.state, released.generation, released.fencing_token),
        (LeaseState::Released, MAX_GENERATION, MAX_GENERATION)
    );
    code(
        r.acquire(&request("holder-b", "idem-ceiling-0002", 60)),
        "fencing_exhausted",
    );
    code(
        r.renew(&lease.lease_id, MAX_GENERATION, 7200, "idem-ceiling-0004"),
        "stale_generation",
    );
    // A live lease on the reserved generation is a corrupt snapshot.
    let mut v = held.clone();
    v["leases"][id]["state"] = json!("active");
    v["leases"][id]["released_at"] = Value::Null;
    v["leases"][id]["prior_token"] = Value::Null;
    v["leases"][id]["keys"] = json!([key.clone()]);
    v["leases"][id]["idempotency_key"] = json!(key);
    v["resources"]["slot-build-01"]["lease_id"] = json!(id);
    v["leases"][id]["generation"] = json!(MAX_GENERATION);
    v["leases"][id]["fencing_token"] = json!(MAX_GENERATION);
    v["idempotency"][key.as_str()]["generation"] = json!(MAX_GENERATION);
    v["resources"]["slot-build-01"]["generation"] = json!(MAX_GENERATION);
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    // An anchor past the ceiling is a corrupt snapshot, not a grant.
    let mut v = held.clone();
    v["resources"]["slot-build-01"]["generation"] = json!(u64::MAX);
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    restore(&dir, &held);
    // Another resource is unaffected by the exhausted one.
    let other = r
        .acquire(&typed(
            ResourceType::LocalDevice,
            "phone-01",
            "idem-ceiling-0005",
        ))
        .unwrap();
    assert_eq!(other.generation, 1);
}

#[test]
fn a_state_directory_that_moved_or_opened_up_is_refused() {
    let base = tempfile::tempdir().unwrap();
    let other = base.path().join("other");
    fs::create_dir(&other).unwrap();
    std::os::unix::fs::symlink(&other, base.path().join("link")).unwrap();
    // A symlink as the final target, with or without a trailing slash.
    code(
        LeaseRegistry::open(base.path().join("link")),
        "unsafe_state_directory",
    );
    code(
        LeaseRegistry::open(base.path().join("link").join("")),
        "unsafe_state_directory",
    );
    // A symlink anywhere in the parent chain.
    code(
        LeaseRegistry::open(base.path().join("link").join("leases")),
        "unsafe_state_directory",
    );
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-drift-0001", 3600))
        .unwrap();
    // Group or other permission bits.
    fs::set_permissions(&dir, fs::Permissions::from_mode(0o777)).unwrap();
    code(
        r.verify(&lease.lease_id, lease.fencing_token),
        "unsafe_state_directory",
    );
    code(
        r.release(&lease.lease_id, lease.fencing_token),
        "unsafe_state_directory",
    );
    code(LeaseRegistry::open(&dir), "unsafe_state_directory");
    fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
    assert_eq!(
        r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
        lease
    );
    // The directory replaced by a symlink to another private directory.
    let moved = base.path().join("moved");
    fs::rename(&dir, &moved).unwrap();
    std::os::unix::fs::symlink(&other, &dir).unwrap();
    code(
        r.verify(&lease.lease_id, lease.fencing_token),
        "unsafe_state_directory",
    );
    code(r.active("slot-build-01"), "unsafe_state_directory");
    assert_eq!(
        fs::read_dir(&other).unwrap().count(),
        0,
        "no file reaches the symlink target"
    );
    code(LeaseRegistry::open(&dir), "unsafe_state_directory");
    fs::remove_file(&dir).unwrap();
    fs::rename(&moved, &dir).unwrap();
    assert_eq!(
        r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
        lease
    );
    // The directory swapped for a different one with the same permissions.
    fs::rename(&dir, &moved).unwrap();
    fs::create_dir(&dir).unwrap();
    fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
    code(
        r.verify(&lease.lease_id, lease.fencing_token),
        "unsafe_state_directory",
    );
    assert_eq!(
        fs::read_dir(&dir).unwrap().count(),
        0,
        "no lock or state is written to the replacement"
    );
    fs::remove_dir(&dir).unwrap();
    fs::rename(&moved, &dir).unwrap();
    assert_eq!(
        r.release(&lease.lease_id, lease.fencing_token)
            .unwrap()
            .state,
        LeaseState::Released
    );
}

#[test]
fn receipt_inputs_cannot_loop_spoof_a_broker_or_leak() {
    let c = Case::new();
    let lease = c
        .registry
        .acquire(&request("holder-a", "idem-bounds-0001", 60))
        .unwrap();
    let ok = context(1);
    let with = |f: &dyn Fn(&mut ReceiptContext)| {
        let mut ctx = ok.clone();
        f(&mut ctx);
        ctx
    };
    let reported = |f: &dyn Fn(&mut Provenance)| {
        with(&mut |ctx| {
            ctx.provenance = Provenance {
                tier: "reported".into(),
                broker_id: None,
                broker_digest: None,
                ..ctx.provenance.clone()
            };
            f(&mut ctx.provenance);
        })
    };
    for bad in [
        // A self-looping chain.
        with(&mut |ctx| ctx.correlation.parent_receipt_id = Some(ok.receipt_id.clone())),
        with(&mut |ctx| {
            ctx.correlation.sequence = 2;
            ctx.correlation.parent_receipt_id = Some(ctx.receipt_id.clone());
            ctx.correlation.parent_digest = ok.provenance.broker_digest.clone();
        }),
        // A non-broker tier carrying a broker identity.
        reported(&mut |p| p.broker_id = Some("broker-synthetic-0001".into())),
        reported(&mut |p| {
            p.broker_digest = Some(
                "sha256:1111111111111111111111111111111111111111111111111111111111111111".into(),
            )
        }),
        with(&mut |ctx| ctx.provenance.tier = "observed".into()),
        // Credential and path prefixes inside otherwise valid identifiers.
        with(&mut |ctx| ctx.provenance.issuer = "sk-abcdefghijklmnop".into()),
        with(&mut |ctx| ctx.provenance.issuer = "xoxb-1234567890".into()),
        with(&mut |ctx| ctx.provenance.issuer = "ghp-abcdefghijklmnop".into()),
        with(&mut |ctx| ctx.provenance.issuer = "broker-secret-0001".into()),
        with(&mut |ctx| ctx.correlation.run_id = "run-passwd-0001".into()),
    ] {
        code(lease.receipt(&bad), "invalid_receipt_context");
    }
    assert!(lease.receipt(&ok).is_ok());
    assert!(lease.receipt(&reported(&mut |_| {})).is_ok());
}
/// The frozen validator's `lease_fingerprint`: the canonical form of the
/// grant identity fields, whatever the lifecycle state.
fn lease_fingerprint(receipt: &Value) -> String {
    let lease = &receipt["lease"];
    let body: serde_json::Map<String, Value> = [
        "lease_id",
        "scope",
        "fencing_token",
        "generation",
        "ttl_seconds",
        "acquired_at",
    ]
    .iter()
    .map(|k| (k.to_string(), lease[k].clone()))
    .collect();
    format!(
        "sha256:{:x}",
        Sha256::digest(serde_json::to_vec(&body).unwrap())
    )
}
/// One receipt chain, linked the way correlation E requires.
struct Chain {
    sequence: u32,
    last_id: Option<String>,
    last_digest: Option<String>,
}
impl Chain {
    fn new() -> Self {
        Self {
            sequence: 0,
            last_id: None,
            last_digest: None,
        }
    }
    fn receipt(&mut self, lease: &Lease) -> Value {
        self.sequence += 1;
        let ctx = ReceiptContext {
            receipt_id: format!("rcpt-lease-{:04}", self.sequence),
            correlation: Correlation {
                project_id: "proj-synthetic-alpha".into(),
                run_id: "run-synthetic-0001".into(),
                task_id: "task-synthetic-0001".into(),
                dispatch_id: "dispatch-synthetic-0001".into(),
                sequence: self.sequence,
                parent_receipt_id: self.last_id.clone(),
                parent_digest: self.last_digest.clone(),
            },
            provenance: context(1).provenance,
        };
        let receipt = lease.receipt(&ctx).unwrap();
        self.last_id = Some(ctx.receipt_id);
        self.last_digest = Some(receipt["digest"].as_str().unwrap().to_owned());
        receipt
    }
}
/// The receiver's context before each receipt, accumulated the way a real
/// consumer keeps it: every accepted receipt advances the resource and lease
/// anchors, the idempotency table, the parents, the seen ids and the sequence.
fn consumer_cases(receipts: &[Value]) -> Vec<(Value, Value)> {
    let mut resource_anchors = serde_json::Map::new();
    let mut lease_anchors = serde_json::Map::new();
    let mut keys = serde_json::Map::new();
    let mut parents = serde_json::Map::new();
    let mut seen: Vec<Value> = vec![];
    let mut last_sequence: Option<u64> = None;
    let mut last_receipt_id: Option<String> = None;
    let mut cases = vec![];
    for receipt in receipts {
        let now = rfc3339(receipt["issued_at"].as_str().unwrap()) + chrono::Duration::seconds(1);
        let mut context = json!({
            "project_id": receipt["correlation"]["project_id"],
            "run_id": receipt["correlation"]["run_id"],
            "task_id": receipt["correlation"]["task_id"],
            "now": now.to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
            "seen_receipt_ids": seen.clone(),
            "parents": Value::Object(parents.clone()),
            "trusted_brokers": {
                "broker-synthetic-0001":
                    "sha256:1111111111111111111111111111111111111111111111111111111111111111"
            },
            "resource_anchors": Value::Object(resource_anchors.clone()),
            "lease_anchors": Value::Object(lease_anchors.clone()),
            "idempotency": Value::Object(keys.clone()),
        });
        if let Some(sequence) = last_sequence {
            context["last_sequence"] = json!(sequence);
        }
        if let Some(id) = &last_receipt_id {
            context["last_receipt_id"] = json!(id);
        }
        if receipt["status"] == "revoked" {
            context["accept_revocation"] = json!(true);
        }
        cases.push((receipt.clone(), context));
        let lease = &receipt["lease"];
        resource_anchors.insert(
            lease["scope"]["resource_id"].as_str().unwrap().into(),
            json!({"fencing_token": lease["fencing_token"], "generation": lease["generation"]}),
        );
        lease_anchors.insert(
            lease["lease_id"].as_str().unwrap().into(),
            lease["fencing_token"].clone(),
        );
        keys.insert(
            lease["idempotency_key"].as_str().unwrap().into(),
            json!(lease_fingerprint(receipt)),
        );
        parents.insert(
            receipt["receipt_id"].as_str().unwrap().into(),
            receipt["digest"].clone(),
        );
        seen.push(receipt["receipt_id"].clone());
        last_sequence = Some(receipt["correlation"]["sequence"].as_u64().unwrap());
        last_receipt_id = Some(receipt["receipt_id"].as_str().unwrap().to_owned());
    }
    cases
}
/// Run the frozen `lease_validator.py` over the cases. A non-zero exit is a
/// failure of this test, never a silent skip.
fn frozen_verdicts(cases: &[(Value, Value)]) -> Vec<String> {
    let scratch = tempfile::tempdir().unwrap();
    let script = scratch.path().join("verify.py");
    fs::write(
        &script,
        r#"
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("lease_validator", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
cases = json.load(open(sys.argv[2]))
print(json.dumps([module.verify(c["receipt"], c["context"]) for c in cases]))
"#,
    )
    .unwrap();
    let path = scratch.path().join("cases.json");
    fs::write(
        &path,
        serde_json::to_vec(
            &cases
                .iter()
                .map(|(receipt, context)| json!({"receipt": receipt, "context": context}))
                .collect::<Vec<_>>(),
        )
        .unwrap(),
    )
    .unwrap();
    let validator = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/contracts/resource_lease/lease_validator.py");
    let out = Command::new("python3")
        .arg("-B")
        .arg(&script)
        .arg(&validator)
        .arg(&path)
        .output()
        .expect("python3 runs the frozen validator");
    judge(&out, cases.len())
}
/// Judge one run of the frozen validator. A non-zero exit, anything on
/// stderr, an empty result or a result that is not one verdict per case is a
/// failure of the test, never a silent pass.
fn judge(out: &std::process::Output, cases: usize) -> Vec<String> {
    assert!(
        out.status.success(),
        "the frozen validator exited with {:?}",
        out.status.code()
    );
    assert!(
        out.stderr.is_empty(),
        "the frozen validator wrote to stderr: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    let verdicts: Vec<String> = serde_json::from_slice(&out.stdout).expect("one verdict per case");
    assert!(
        !verdicts.is_empty(),
        "the frozen validator returned nothing"
    );
    assert_eq!(
        verdicts.len(),
        cases,
        "the frozen validator returned {} verdicts for {cases} cases",
        verdicts.len()
    );
    verdicts
}
/// Every receipt of the chain is accepted by the frozen validator.
fn assert_all_accepted(receipts: &[Value]) {
    let cases = consumer_cases(receipts);
    let verdicts = frozen_verdicts(&cases);
    for (n, verdict) in verdicts.iter().enumerate() {
        assert_eq!(verdict, "accept", "receipt {n}: {}", cases[n].0);
    }
}

#[test]
fn a_twelve_step_chain_passes_the_frozen_validator_with_real_anchors() {
    let c = Case::new();
    let r = &c.registry;
    let mut chain = Chain::new();
    let mut receipts = vec![];
    let a = r
        .acquire(&request("holder-a", "idem-chain-a-0001", 60))
        .unwrap();
    receipts.push(chain.receipt(&a));
    let a = r
        .renew(&a.lease_id, a.fencing_token, 120, "idem-chain-a-0002")
        .unwrap();
    receipts.push(chain.receipt(&a));
    let a = r
        .renew(&a.lease_id, a.fencing_token, 180, "idem-chain-a-0003")
        .unwrap();
    receipts.push(chain.receipt(&a));
    let a = r.release(&a.lease_id, a.fencing_token).unwrap();
    receipts.push(chain.receipt(&a));
    let b = r
        .acquire(&request("holder-b", "idem-chain-b-0001", 60))
        .unwrap();
    receipts.push(chain.receipt(&b));
    let b = r
        .renew(&b.lease_id, b.fencing_token, 120, "idem-chain-b-0002")
        .unwrap();
    receipts.push(chain.receipt(&b));
    let b = r.revoke(&b.lease_id).unwrap();
    receipts.push(chain.receipt(&b));
    let d = r
        .acquire(&typed(
            ResourceType::LocalSimulator,
            "sim-chain",
            "idem-chain-c-0001",
        ))
        .unwrap();
    receipts.push(chain.receipt(&d));
    let d = r
        .renew(&d.lease_id, d.fencing_token, 120, "idem-chain-c-0002")
        .unwrap();
    receipts.push(chain.receipt(&d));
    let d = r.release(&d.lease_id, d.fencing_token).unwrap();
    receipts.push(chain.receipt(&d));
    let e = r
        .acquire(&request("holder-e", "idem-chain-e-0001", 60))
        .unwrap();
    receipts.push(chain.receipt(&e));
    let e = r
        .renew(&e.lease_id, e.fencing_token, 300, "idem-chain-e-0002")
        .unwrap();
    receipts.push(chain.receipt(&e));
    assert_eq!(receipts.len(), 12);
    assert_all_accepted(&receipts);
}

#[test]
fn three_short_chains_pass_the_frozen_validator_with_real_anchors() {
    // acquire -> renew -> release
    let c = Case::new();
    let r = &c.registry;
    let mut chain = Chain::new();
    let a = r
        .acquire(&request("holder-a", "idem-short-a-0001", 60))
        .unwrap();
    let mut receipts = vec![chain.receipt(&a)];
    let a = r
        .renew(&a.lease_id, a.fencing_token, 120, "idem-short-a-0002")
        .unwrap();
    receipts.push(chain.receipt(&a));
    let a = r.release(&a.lease_id, a.fencing_token).unwrap();
    receipts.push(chain.receipt(&a));
    assert_all_accepted(&receipts);

    // acquire -> renew -> revoke
    let c = Case::new();
    let r = &c.registry;
    let mut chain = Chain::new();
    let b = r
        .acquire(&request("holder-b", "idem-short-b-0001", 60))
        .unwrap();
    let mut receipts = vec![chain.receipt(&b)];
    let b = r
        .renew(&b.lease_id, b.fencing_token, 120, "idem-short-b-0002")
        .unwrap();
    receipts.push(chain.receipt(&b));
    let b = r.revoke(&b.lease_id).unwrap();
    receipts.push(chain.receipt(&b));
    assert_all_accepted(&receipts);

    // acquire -> renew -> expiry -> a new lease takes the resource over
    let c = Case::new();
    let r = &c.registry;
    let mut chain = Chain::new();
    let d = r
        .acquire(&request("holder-d", "idem-short-d-0001", 2))
        .unwrap();
    let mut receipts = vec![chain.receipt(&d)];
    let d = r
        .renew(&d.lease_id, d.fencing_token, 3, "idem-short-d-0002")
        .unwrap();
    receipts.push(chain.receipt(&d));
    thread::sleep(Duration::from_millis(3300));
    assert!(r.active("slot-build-01").unwrap().is_none());
    let e = r
        .acquire(&request("holder-e", "idem-short-e-0001", 60))
        .unwrap();
    receipts.push(chain.receipt(&e));
    assert_all_accepted(&receipts);
}

#[test]
fn a_bound_key_is_kept_and_never_grants_again() {
    let c = Case::new();
    let r = &c.registry;
    let first = r
        .acquire(&request("holder-a", "idem-keep-0001", 300))
        .unwrap();
    let second = r
        .renew(&first.lease_id, first.fencing_token, 600, "idem-keep-0002")
        .unwrap();
    // The grant key is still bound: a renewal under it is a conflict, and a
    // replay of the grant itself is stale, never a fresh grant.
    code(
        r.renew(
            &second.lease_id,
            second.fencing_token,
            900,
            "idem-keep-0001",
        ),
        "idempotency_conflict",
    );
    code(
        r.acquire(&request("holder-a", "idem-keep-0001", 300)),
        "stale_generation",
    );
    assert_eq!(r.lease(&first.lease_id).unwrap(), second);
    // A key bound at an earlier generation never renews again.
    let third = r
        .renew(
            &second.lease_id,
            second.fencing_token,
            900,
            "idem-keep-0003",
        )
        .unwrap();
    code(
        r.renew(&third.lease_id, third.fencing_token, 600, "idem-keep-0002"),
        "stale_generation",
    );
    // Once the lease is over, none of its keys can start anything.
    let released = r.release(&third.lease_id, third.fencing_token).unwrap();
    code(
        r.acquire(&request("holder-a", "idem-keep-0001", 300)),
        "lease_not_active",
    );
    code(
        r.acquire(&request("holder-a", "idem-keep-0001", 301)),
        "idempotency_conflict",
    );
    code(
        r.renew(&third.lease_id, third.fencing_token, 900, "idem-keep-0003"),
        "lease_not_active",
    );
    assert_eq!(r.lease(&first.lease_id).unwrap(), released);
    assert!(r.active("slot-build-01").unwrap().is_none());
    // A takeover turns the grant replay stale, like every other call on a
    // dead record; a conflicting parameter stays a conflict.
    let next = r
        .acquire(&request("holder-b", "idem-keep-0004", 300))
        .unwrap();
    code(
        r.acquire(&request("holder-a", "idem-keep-0001", 300)),
        "stale_generation",
    );
    code(
        r.acquire(&request("holder-a", "idem-keep-0001", 301)),
        "idempotency_conflict",
    );
    assert_eq!(r.active("slot-build-01").unwrap(), Some(next));
}

#[test]
fn a_repointed_key_or_an_emptied_key_table_is_refused() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let first = r
        .acquire(&request("holder-a", "idem-audit-0001", 60))
        .unwrap();
    r.acquire(&LeaseRequest {
        resource_id: "slot-build-02",
        ..request("holder-b", "idem-audit-0002", 60)
    })
    .unwrap();
    let good = snapshot(&dir);
    // The key of one grant carries the fingerprint of the other one.
    let mut v = good.clone();
    let other = v["idempotency"]["idem-audit-0002"]["fingerprint"].clone();
    v["idempotency"]["idem-audit-0001"]["fingerprint"] = other;
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    code(
        r.acquire(&LeaseRequest {
            resource_id: "slot-build-02",
            ..request("holder-a", "idem-audit-0001", 60)
        }),
        "invalid_lease_state",
    );
    // An emptied table, and a table with one key trimmed out of it.
    let mut v = good.clone();
    v["idempotency"] = json!({});
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    code(
        r.verify(&first.lease_id, first.fencing_token),
        "invalid_lease_state",
    );
    let mut v = good.clone();
    v["idempotency"]
        .as_object_mut()
        .unwrap()
        .remove("idem-audit-0002");
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    // A key history that claims a key the table does not hold is refused too.
    let mut v = good.clone();
    v["leases"][first.lease_id.as_str()]["keys"] = json!(["idem-audit-0001", "idem-audit-0009"]);
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    restore(&dir, &good);
    assert_eq!(
        r.verify(&first.lease_id, first.fencing_token).unwrap(),
        first
    );
}

#[test]
fn a_renewal_that_would_leave_year_9999_is_refused_before_it_is_written() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-year-0001", 300))
        .unwrap();
    let mut v = snapshot(&dir);
    v["leases"][lease.lease_id.as_str()]["acquired_at"] = json!("9999-12-31T23:54:59.999Z");
    restore(&dir, &v);
    // The edited snapshot is legal on its own: 300 s still ends inside 9999.
    let before = r.verify(&lease.lease_id, lease.fencing_token).unwrap();
    assert_eq!(before.acquired_at, "9999-12-31T23:54:59.999Z");
    let good = snapshot(&dir);
    code(
        r.renew(&lease.lease_id, lease.fencing_token, 600, "idem-year-0002"),
        "invalid_lease_state",
    );
    assert_eq!(snapshot(&dir), good, "a refused renewal writes nothing");
    assert_eq!(
        r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
        before
    );
    let receipt = before.receipt(&context(1)).unwrap();
    assert_eq!(receipt["expires_at"], "9999-12-31T23:59:59.999Z");
    assert_eq!(receipt["lease"]["ttl_seconds"], json!(300));
}

#[test]
fn a_symlink_anywhere_in_the_path_is_refused_whatever_it_points_at() {
    let base = tempfile::tempdir().unwrap();
    // A link the caller made itself, pointing at a system directory.
    let alias = base.path().join("alias");
    std::os::unix::fs::symlink("/private/tmp", &alias).unwrap();
    code(LeaseRegistry::open(&alias), "unsafe_state_directory");
    code(
        LeaseRegistry::open(alias.join("leases")),
        "unsafe_state_directory",
    );
    // A parent moved away and replaced by a link back to the same inode.
    let parent = base.path().join("parent");
    fs::create_dir(&parent).unwrap();
    let r = LeaseRegistry::open(parent.join("leases")).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-link-0001", 60))
        .unwrap();
    assert_eq!(
        r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
        lease
    );
    let moved = base.path().join("moved");
    fs::rename(&parent, &moved).unwrap();
    std::os::unix::fs::symlink(&moved, &parent).unwrap();
    code(
        r.verify(&lease.lease_id, lease.fencing_token),
        "unsafe_state_directory",
    );
    code(r.active("slot-build-01"), "unsafe_state_directory");
}

#[test]
fn short_credentials_and_an_incomplete_broker_identity_are_refused() {
    let c = Case::new();
    let r = &c.registry;
    for reason in [
        "sk-abcdef",
        "sk-xxxxxxxx",
        "xoxb-123456",
        "xoxb-xxxxxxxx",
        "passwd=hunter2",
        "api-keyx",
        "api_keyz",
        "AKIA123456",
        "ghp_abcdef",
        "bearer abcdef",
        "token=abcdef",
        "secret=abcdef",
        "\\\\server\\share",
        "C:\\build",
    ] {
        code(
            r.acquire(&LeaseRequest {
                reason: Some(reason),
                ..request("holder-a", "idem-leak-0001", 60)
            }),
            "invalid_reason",
        );
    }
    assert!(r.active("slot-build-01").unwrap().is_none());
    let lease = r
        .acquire(&request("holder-a", "idem-leak-0002", 60))
        .unwrap();
    let ok = context(1);
    for bad in [
        Provenance {
            broker_id: None,
            ..ok.provenance.clone()
        },
        Provenance {
            broker_digest: None,
            ..ok.provenance.clone()
        },
    ] {
        code(
            lease.receipt(&ReceiptContext {
                provenance: bad,
                ..ok.clone()
            }),
            "invalid_receipt_context",
        );
    }
    assert!(lease.receipt(&ok).is_ok());
}

#[test]
fn sixty_four_threads_adopt_one_cold_directory_without_an_error() {
    const THREADS: usize = 64;
    const ROUNDS: usize = 32;
    let base = tempfile::tempdir().unwrap();
    let path = base.path().join("cold").join("leases");
    let start = Arc::new(Barrier::new(THREADS));
    let workers: Vec<_> = (0..THREADS)
        .map(|_| {
            let start = Arc::clone(&start);
            let path = path.clone();
            thread::spawn(move || {
                start.wait();
                let mut errors = 0;
                for _ in 0..ROUNDS {
                    if LeaseRegistry::open(&path).is_err() {
                        errors += 1;
                    }
                }
                errors
            })
        })
        .collect();
    let errors: usize = workers.into_iter().map(|w| w.join().unwrap()).sum();
    assert_eq!(errors, 0);
}

/// The fingerprint `acquire` binds to a grant key, recomputed from a record.
fn grant_fingerprint(lease: &Value) -> String {
    let body = json!([
        lease["scope"]["holder"],
        lease["scope"]["resource_type"],
        lease["scope"]["resource_id"],
        lease["ttl_seconds"],
        lease["decision_receipt_id"],
        lease["reason"],
    ]);
    format!("{:x}", Sha256::digest(serde_json::to_vec(&body).unwrap()))
}
/// The key a terminal transition derives, recomputed from its inputs.
fn terminal_key(lease_id: &str, generation: u64, revoked: bool, nonce: u64) -> String {
    let kind = if revoked { "rev" } else { "rel" };
    let hash = format!(
        "{:x}",
        Sha256::digest(
            serde_json::to_vec(&json!(["terminal-key", lease_id, generation, kind, nonce]))
                .unwrap()
        )
    );
    format!("term-{kind}-{}", &hash[..32])
}
/// The fingerprint a terminal transition binds to its own key.
fn terminal_fingerprint(lease_id: &str, ttl: u64, generation: u64, revoked: bool) -> String {
    format!(
        "{:x}",
        Sha256::digest(
            serde_json::to_vec(&json!(["terminal", lease_id, ttl, generation, revoked])).unwrap()
        )
    )
}
/// One terminated lease with a full key history, as the registry writes it.
fn terminated_pad(v: &mut Value, template: &Value, n: usize) {
    let lease_id = format!("z{n:07}");
    let resource = format!("p{n:07}");
    let key = format!("q{n:07}");
    let mut l = template.clone();
    l["lease_id"] = json!(lease_id);
    l["idempotency_key"] = json!(key);
    l["keys"] = json!([key]);
    l["state"] = json!("released");
    l["released_at"] = json!(l["acquired_at"]);
    l["prior_token"] = json!(l["fencing_token"]);
    l["scope"]["resource_id"] = json!(resource);
    let grant = grant_fingerprint(&l);
    let (generation, ttl) = (l["generation"].as_u64().unwrap(), l["ttl_seconds"].clone());
    let next = generation + 1;
    l["generation"] = json!(next);
    l["fencing_token"] = json!(next);
    let term = terminal_key(&lease_id, next, false, 0);
    l["idempotency_key"] = json!(term);
    l["keys"] = json!([key, term]);
    v["idempotency"][&key] = json!({
        "fingerprint": grant,
        "lease_id": lease_id,
        "generation": generation,
        "ttl_seconds": ttl,
        "grant": true,
    });
    v["idempotency"][&term] = json!({
        "fingerprint": terminal_fingerprint(&lease_id, ttl.as_u64().unwrap(), next, false),
        "lease_id": lease_id,
        "generation": next,
        "ttl_seconds": ttl,
        "grant": false,
    });
    v["resources"][&resource] = json!({"generation": next, "lease_id": null});
    v["leases"][&lease_id] = l;
}
/// Fill a snapshot with terminated history until it sits exactly on the room
/// the registry keeps for the live leases it still holds.
fn fill_to_limit(dir: &Path, v: &mut Value, live: &[Lease]) {
    const MAX: usize = 8 << 20;
    let full = MAX - live.iter().map(|l| 640 + l.lease_id.len()).sum::<usize>();
    let template = v["leases"][live[0].lease_id.as_str()].clone();
    let mut n = 0usize;
    let mut size = serde_json::to_vec(&v).unwrap().len();
    terminated_pad(v, &template, n);
    n += 1;
    let per = serde_json::to_vec(&v).unwrap().len() - size;
    size += per;
    while size + per + 400 <= full {
        let batch = ((full - 400 - size) / per).clamp(1, 4096);
        for _ in 0..batch {
            terminated_pad(v, &template, n);
            n += 1;
        }
        size = serde_json::to_vec(&v).unwrap().len();
    }
    // `reason` of the pad leases takes the last bytes; the fingerprint of the
    // padded lease follows its reason.
    let pads: Vec<String> = v["leases"]
        .as_object()
        .unwrap()
        .keys()
        .filter(|k| k.starts_with('z'))
        .cloned()
        .collect();
    let mut it = pads.into_iter();
    while size < full {
        let id = it.next().expect("room to pad");
        let chars = (full - size + 2).clamp(1, 200);
        v["leases"][&id]["reason"] = json!("p".repeat(chars));
        let grant = grant_fingerprint(&v["leases"][&id]);
        let keys = v["leases"][&id]["keys"].clone();
        v["idempotency"][keys[0].as_str().unwrap()]["fingerprint"] = json!(grant);
        let next = serde_json::to_vec(&v).unwrap().len();
        assert!(next <= full, "{next} > {full}");
        size = next;
    }
    assert_eq!(size, full);
    restore(dir, v);
}

/// Every live lease can still be terminated once the snapshot sits on the
/// room the registry keeps for them, whatever the length of their keys.
fn all_live_leases_end_at_the_ceiling(live: &[(&str, String)]) {
    const MAX: usize = 8 << 20;
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let leases: Vec<Lease> = live
        .iter()
        .enumerate()
        .map(|(n, (resource, key))| {
            r.acquire(&LeaseRequest {
                resource_id: resource,
                ..request(&format!("holder-{n:02}"), key, 3600)
            })
            .unwrap()
        })
        .collect();
    let mut v = snapshot(&dir);
    fill_to_limit(&dir, &mut v, &leases);
    for lease in &leases {
        assert_eq!(
            r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
            *lease
        );
    }
    code(
        r.acquire(&LeaseRequest {
            resource_id: "zz",
            ..request("holder-zz", "idem-full-9999", 3600)
        }),
        "lease_state_too_large",
    );
    for (n, lease) in leases.iter().enumerate() {
        let ended = if n % 2 == 0 {
            r.release(&lease.lease_id, lease.fencing_token).unwrap()
        } else {
            r.revoke(&lease.lease_id).unwrap()
        };
        assert!(matches!(
            ended.state,
            LeaseState::Released | LeaseState::Revoked
        ));
        assert!(fs::metadata(dir.join("leases.json")).unwrap().len() as usize <= MAX);
    }
    assert!(r.active(live[0].0).unwrap().is_none());
}

#[test]
fn two_short_resources_with_long_keys_both_end_at_the_ceiling() {
    all_live_leases_end_at_the_ceiling(&[
        ("aa", "k".repeat(32)),
        ("bb", format!("{}-2", "k".repeat(32))),
    ]);
}

#[test]
fn three_leases_with_the_shortest_keys_all_end_at_the_ceiling() {
    all_live_leases_end_at_the_ceiling(&[
        ("res-a", "k0000001".into()),
        ("res-b", "k0000002".into()),
        ("res-c", "k0000003".into()),
    ]);
}

#[test]
fn four_leases_with_the_longest_keys_all_end_at_the_ceiling() {
    all_live_leases_end_at_the_ceiling(&[
        ("res-a", "x".repeat(128)),
        ("res-b", format!("{}y", "x".repeat(127))),
        ("res-c", format!("{}z", "x".repeat(127))),
        ("res-d", format!("{}w", "x".repeat(127))),
    ]);
}

#[test]
fn a_terminal_key_never_collides_with_the_keys_before_it() {
    // A key at the full length the contract allows, then both transitions.
    let long = "x".repeat(128);
    for revoke in [false, true] {
        let c = Case::new();
        let r = &c.registry;
        let mut chain = Chain::new();
        let lease = r.acquire(&request("holder-a", &long, 60)).unwrap();
        let mut receipts = vec![chain.receipt(&lease)];
        let ended = if revoke {
            r.revoke(&lease.lease_id).unwrap()
        } else {
            r.release(&lease.lease_id, lease.fencing_token).unwrap()
        };
        assert_ne!(ended.idempotency_key, long);
        assert!(ended.idempotency_key.len() <= 128);
        receipts.push(chain.receipt(&ended));
        assert_all_accepted(&receipts);
    }
    // A key that is the prefix of another one, on two resources.
    for (second, revoke) in [("grant-rr-released", false), ("grant-rr-revoked", true)] {
        let c = Case::new();
        let r = &c.registry;
        let rr = r
            .acquire(&LeaseRequest {
                resource_id: "rr",
                ..request("holder-r", "grant-rr", 60)
            })
            .unwrap();
        let ss = r
            .acquire(&LeaseRequest {
                resource_id: "ss",
                ..request("holder-s", second, 60)
            })
            .unwrap();
        let ss = if revoke {
            r.revoke(&ss.lease_id).unwrap()
        } else {
            r.release(&ss.lease_id, ss.fencing_token).unwrap()
        };
        assert_ne!(ss.idempotency_key, second);
        let rr = if revoke {
            r.revoke(&rr.lease_id).unwrap()
        } else {
            r.release(&rr.lease_id, rr.fencing_token).unwrap()
        };
        assert_ne!(rr.idempotency_key, "grant-rr");
        assert_ne!(rr.idempotency_key, second);
    }
}

#[test]
fn the_validator_judge_refuses_a_silent_or_truncated_run() {
    use std::os::unix::process::ExitStatusExt;
    let output = |code: i32, stdout: &str, stderr: &str| std::process::Output {
        status: std::process::ExitStatus::from_raw(code),
        stdout: stdout.as_bytes().to_vec(),
        stderr: stderr.as_bytes().to_vec(),
    };
    let refused =
        |out: std::process::Output| std::panic::catch_unwind(move || judge(&out, 2)).is_err();
    assert!(refused(output(0, "[]", "")));
    assert!(refused(output(0, "[\"accept\"]", "")));
    assert!(refused(output(0, "[\"accept\",\"accept\"]", "warning")));
    assert!(refused(output(17 << 8, "[\"accept\",\"accept\"]", "")));
    assert_eq!(
        judge(&output(0, "[\"accept\",\"accept\"]", ""), 2),
        vec!["accept".to_string(), "accept".to_string()]
    );
}

#[test]
fn a_reason_or_an_issuer_that_shows_nothing_is_refused() {
    let c = Case::new();
    let r = &c.registry;
    for reason in [
        "\u{200B}", "\u{2060}", "\u{FEFF}", "\u{00AD}", "\u{034F}", "   ",
    ] {
        code(
            r.acquire(&LeaseRequest {
                reason: Some(reason),
                ..request("holder-a", "idem-hidden-0001", 60)
            }),
            "invalid_reason",
        );
    }
    assert!(r.active("slot-build-01").unwrap().is_none());
    let lease = r
        .acquire(&request("holder-a", "idem-hidden-0002", 60))
        .unwrap();
    let ok = context(1);
    code(
        lease.receipt(&ReceiptContext {
            provenance: Provenance {
                issuer: "issuer\u{200B}one".into(),
                ..ok.provenance.clone()
            },
            ..ok.clone()
        }),
        "invalid_receipt_context",
    );
    assert!(lease.receipt(&ok).is_ok());
}

#[test]
fn every_edit_of_a_key_history_is_refused() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-chain-0001", 300))
        .unwrap();
    let lease = r
        .renew(&lease.lease_id, lease.fencing_token, 600, "idem-chain-0002")
        .unwrap();
    let lease = r
        .renew(&lease.lease_id, lease.fencing_token, 900, "idem-chain-0003")
        .unwrap();
    let id = lease.lease_id.clone();
    let good = snapshot(&dir);
    let renewal = |ttl: u64| {
        format!(
            "{:x}",
            Sha256::digest(serde_json::to_vec(&json!([id, ttl])).unwrap())
        )
    };
    let mut cases: Vec<Value> = vec![];
    // The first renewal claims the generation of the second.
    let mut v = good.clone();
    v["idempotency"]["idem-chain-0002"]["generation"] = json!(3);
    cases.push(v);
    // The latest binding claims the generation of the grant.
    let mut v = good.clone();
    v["idempotency"]["idem-chain-0003"]["generation"] = json!(1);
    cases.push(v);
    // The grant claims the generation of the latest renewal.
    let mut v = good.clone();
    v["idempotency"]["idem-chain-0001"]["generation"] = json!(3);
    cases.push(v);
    // The grant and the first renewal trade places.
    let mut v = good.clone();
    v["leases"][&id]["keys"] = json!(["idem-chain-0002", "idem-chain-0001", "idem-chain-0003"]);
    cases.push(v);
    // The middle renewal is gone from both tables.
    let mut v = good.clone();
    v["idempotency"]
        .as_object_mut()
        .unwrap()
        .remove("idem-chain-0002");
    v["leases"][&id]["keys"] = json!(["idem-chain-0001", "idem-chain-0003"]);
    cases.push(v);
    // The lease claims a longer ttl than its last renewal.
    let mut v = good.clone();
    v["leases"][&id]["ttl_seconds"] = json!(1200);
    cases.push(v);
    // The latest binding is lowered, fingerprint and all.
    let mut v = good.clone();
    v["idempotency"]["idem-chain-0003"]["ttl_seconds"] = json!(700);
    v["idempotency"]["idem-chain-0003"]["fingerprint"] = json!(renewal(700));
    cases.push(v);
    assert_eq!(cases.len(), 7);
    for v in &cases {
        restore(&dir, v);
        code(r.active("slot-build-01"), "invalid_lease_state");
        code(r.verify(&id, lease.fencing_token), "invalid_lease_state");
        code(r.lease(&id), "invalid_lease_state");
    }
    restore(&dir, &good);
    assert_eq!(r.verify(&id, lease.fencing_token).unwrap(), lease);
}

#[test]
fn a_takeover_outranks_every_other_answer_for_a_dead_lease() {
    let c = Case::new();
    let r = &c.registry;
    let a = r
        .acquire(&request("holder-a", "idem-take-0001", 60))
        .unwrap();
    let revoked = r.revoke(&a.lease_id).unwrap();
    // While the resource is free, both repeats are simply not active.
    code(r.revoke(&a.lease_id), "lease_not_active");
    code(r.release(&a.lease_id, a.fencing_token), "lease_not_active");
    // While the resource is free, the replay of the revoked grant key is not
    // active either.
    code(
        r.acquire(&request("holder-a", "idem-take-0001", 60)),
        "lease_not_active",
    );
    let b = r
        .acquire(&request("holder-b", "idem-take-0002", 60))
        .unwrap();
    // Once a later lease holds it, every call on the dead record is stale.
    for token in [a.fencing_token, b.fencing_token, 0] {
        code(r.release(&a.lease_id, token), "stale_generation");
    }
    code(r.revoke(&a.lease_id), "stale_generation");
    code(
        r.acquire(&request("holder-a", "idem-take-0001", 60)),
        "stale_generation",
    );
    assert_eq!(r.lease(&a.lease_id).unwrap(), revoked);
    // A released lease keeps its idempotent replay until a takeover.
    let d = r
        .acquire(&LeaseRequest {
            resource_id: "res-d",
            ..request("holder-d", "idem-take-0003", 60)
        })
        .unwrap();
    let released = r.release(&d.lease_id, d.fencing_token).unwrap();
    assert_eq!(r.release(&d.lease_id, d.fencing_token).unwrap(), released);
    r.acquire(&LeaseRequest {
        resource_id: "res-d",
        ..request("holder-e", "idem-take-0004", 60)
    })
    .unwrap();
    code(r.release(&d.lease_id, d.fencing_token), "stale_generation");
    code(r.revoke(&d.lease_id), "stale_generation");
}

#[test]
fn only_the_frozen_rfc3339_shape_is_accepted() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-time-0001", 300))
        .unwrap();
    let id = lease.lease_id.as_str();
    let good = snapshot(&dir);
    for text in [
        "2027-01-15 11:00:00Z",
        "2027-01-15t11:00:00Z",
        "0000-01-01T00:00:00Z",
        "9999-12-31T23:59:59-23:59",
        "0001-01-01T00:00:00+05:00",
        "2027-01-15T11:00:00",
        "2027-01-15T11:00:00.1234567890Z",
    ] {
        let mut v = good.clone();
        v["leases"][id]["acquired_at"] = json!(text);
        restore(&dir, &v);
        code(r.active("slot-build-01"), "invalid_lease_state");
    }
    // A microsecond fraction survives the round trip: the expiry keeps it, so
    // the frozen validator still reads the window as exactly the ttl.
    let mut v = good.clone();
    v["leases"][id]["acquired_at"] = json!("2027-01-15T11:00:00.123456Z");
    restore(&dir, &v);
    let reloaded = r.verify(&lease.lease_id, lease.fencing_token).unwrap();
    let receipt = reloaded.receipt(&context(1)).unwrap();
    assert_eq!(receipt["issued_at"], "2027-01-15T11:00:00.123456Z");
    assert_eq!(receipt["expires_at"], "2027-01-15T11:05:00.123456Z");
    assert_all_accepted(&[receipt]);
    restore(&dir, &good);
}

#[test]
fn the_terminal_receipt_at_the_last_generation_passes_the_frozen_validator() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-last-0001", 300))
        .unwrap();
    let key = lease.idempotency_key.clone();
    let id = lease.lease_id.as_str();
    let mut v = snapshot(&dir);
    v["resources"]["slot-build-01"]["generation"] = json!(MAX_ACTIVE_GENERATION);
    v["leases"][id]["generation"] = json!(MAX_ACTIVE_GENERATION);
    v["leases"][id]["fencing_token"] = json!(MAX_ACTIVE_GENERATION);
    v["idempotency"][key.as_str()]["generation"] = json!(MAX_ACTIVE_GENERATION);
    restore(&dir, &v);
    let live = r.verify(&lease.lease_id, MAX_ACTIVE_GENERATION).unwrap();
    let mut chain = Chain::new();
    let mut receipts = vec![chain.receipt(&live)];
    let ended = r.release(&lease.lease_id, MAX_ACTIVE_GENERATION).unwrap();
    assert_eq!(ended.generation, MAX_GENERATION);
    receipts.push(chain.receipt(&ended));
    assert_all_accepted(&receipts);
}

#[test]
fn a_terminal_key_is_derived_past_every_candidate_another_grant_holds() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let mut chain = Chain::new();
    let mut receipts = vec![];
    for (n, revoke) in [false, true].into_iter().enumerate() {
        let lease = r
            .acquire(&LeaseRequest {
                resource_id: "slot-derive",
                ..request("holder-target", &format!("idem-derive-{n:04}"), 60)
            })
            .unwrap();
        receipts.push(chain.receipt(&lease));
        // The generation the terminal transition advances to.
        let advanced = lease.generation + 1;
        // Ordinary grants on other resources already hold the first ten
        // derivations of both roles.
        for i in 0..10u64 {
            for kind in [false, true] {
                let key = terminal_key(&lease.lease_id, advanced, kind, i);
                r.acquire(&LeaseRequest {
                    resource_id: &format!("slot-taken-{n}-{i}-{}", u8::from(kind)),
                    ..request("holder-taken", &key, 60)
                })
                .unwrap();
            }
        }
        let ended = if revoke {
            r.revoke(&lease.lease_id).unwrap()
        } else {
            r.release(&lease.lease_id, lease.fencing_token).unwrap()
        };
        assert_eq!(ended.generation, advanced);
        for i in 0..10u64 {
            assert_ne!(
                ended.idempotency_key,
                terminal_key(&lease.lease_id, advanced, revoke, i)
            );
        }
        assert_eq!(
            ended.idempotency_key,
            terminal_key(&lease.lease_id, advanced, revoke, 10)
        );
        assert_eq!(ended.idempotency_key.len(), 41);
        receipts.push(chain.receipt(&ended));
        // Reloading the snapshot re-audits the key the transition derived.
        assert_eq!(r.lease(&lease.lease_id).unwrap(), ended);
        assert_eq!(
            LeaseRegistry::open(&dir)
                .unwrap()
                .lease(&lease.lease_id)
                .unwrap(),
            ended
        );
    }
    assert_all_accepted(&receipts);
}

#[test]
fn a_binding_that_claims_the_last_generation_is_refused_without_overflow() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    // One lease with a renewal, one released without any.
    let live = r.acquire(&request("holder-a", "grant-rr", 60)).unwrap();
    let live = r
        .renew(&live.lease_id, live.fencing_token, 120, "grant-rr-renew")
        .unwrap();
    let ended = r
        .acquire(&LeaseRequest {
            resource_id: "slot-build-02",
            ..request("holder-b", "grant-ss", 60)
        })
        .unwrap();
    r.release(&ended.lease_id, ended.fencing_token).unwrap();
    let good = snapshot(&dir);
    for key in ["grant-rr", "grant-ss"] {
        let mut v = good.clone();
        v["idempotency"][key]["generation"] = json!(u64::MAX);
        restore(&dir, &v);
        code(r.active("slot-build-01"), "invalid_lease_state");
        code(r.lease(&live.lease_id), "invalid_lease_state");
        code(
            r.verify(&live.lease_id, live.fencing_token),
            "invalid_lease_state",
        );
        code(
            r.acquire(&request("holder-c", "idem-overflow-0001", 60)),
            "invalid_lease_state",
        );
        code(
            r.release(&live.lease_id, live.fencing_token),
            "invalid_lease_state",
        );
        code(
            r.renew(
                &live.lease_id,
                live.fencing_token,
                180,
                "idem-overflow-0002",
            ),
            "invalid_lease_state",
        );
    }
    restore(&dir, &good);
    assert_eq!(r.verify(&live.lease_id, live.fencing_token).unwrap(), live);
}

#[test]
fn every_call_on_a_taken_over_lease_is_stale_whatever_state_it_ended_in() {
    for (n, end) in ["released", "revoked", "expired"].into_iter().enumerate() {
        let base = tempfile::tempdir().unwrap();
        let dir = base.path().join("leases");
        let r = LeaseRegistry::open(&dir).unwrap();
        let ttl = if end == "expired" { 1 } else { 60 };
        let lease = r
            .acquire(&LeaseRequest {
                resource_id: "slot-matrix",
                ..request("holder-a", &format!("idem-matrix-{n:04}"), ttl)
            })
            .unwrap();
        let token = lease.fencing_token;
        match end {
            "released" => {
                r.release(&lease.lease_id, token).unwrap();
            }
            "revoked" => {
                r.revoke(&lease.lease_id).unwrap();
            }
            _ => thread::sleep(Duration::from_millis(1300)),
        }
        // Before a takeover a released record replays its own release, and
        // every other call on a dead record is simply not active, including
        // the replay of the grant key.
        if end == "released" {
            assert!(r.release(&lease.lease_id, token).is_ok());
        } else {
            code(r.release(&lease.lease_id, token), "lease_not_active");
        }
        code(r.revoke(&lease.lease_id), "lease_not_active");
        code(r.verify(&lease.lease_id, token), "lease_not_active");
        code(
            r.acquire(&LeaseRequest {
                resource_id: "slot-matrix",
                ..request("holder-a", &format!("idem-matrix-{n:04}"), ttl)
            }),
            "lease_not_active",
        );
        code(
            r.renew(&lease.lease_id, token, 120, &format!("idem-mat-r{n:04}")),
            "lease_not_active",
        );
        // A later lease takes the resource over.
        r.acquire(&LeaseRequest {
            resource_id: "slot-matrix",
            ..request("holder-b", &format!("idem-mat-t{n:04}"), 60)
        })
        .unwrap();
        code(r.release(&lease.lease_id, token), "stale_generation");
        code(r.revoke(&lease.lease_id), "stale_generation");
        code(r.verify(&lease.lease_id, token), "stale_generation");
        code(
            r.acquire(&LeaseRequest {
                resource_id: "slot-matrix",
                ..request("holder-a", &format!("idem-matrix-{n:04}"), ttl)
            }),
            "stale_generation",
        );
        code(
            r.renew(&lease.lease_id, token, 120, &format!("idem-mat-s{n:04}")),
            "stale_generation",
        );
    }
}

#[test]
fn a_leap_second_is_refused_like_the_frozen_validator_refuses_it() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-leap-0001", 300))
        .unwrap();
    let good = snapshot(&dir);
    for text in [
        "2099-12-31T23:59:60Z",
        "2099-12-31T23:59:60.500Z",
        "2099-12-31T23:59:61Z",
    ] {
        let mut v = good.clone();
        v["leases"][lease.lease_id.as_str()]["acquired_at"] = json!(text);
        restore(&dir, &v);
        code(r.active("slot-build-01"), "invalid_lease_state");
        code(
            r.verify(&lease.lease_id, lease.fencing_token),
            "invalid_lease_state",
        );
        code(
            r.release(&lease.lease_id, lease.fencing_token),
            "invalid_lease_state",
        );
    }
    restore(&dir, &good);
    let receipt = r
        .verify(&lease.lease_id, lease.fencing_token)
        .unwrap()
        .receipt(&context(1))
        .unwrap();
    assert_all_accepted(&[receipt]);
}

#[test]
fn a_reason_that_hides_behind_a_placeholder_blank_is_refused() {
    let c = Case::new();
    let r = &c.registry;
    for (n, reason) in [
        "\u{2065}",
        "\u{3164}",
        "\u{2800}",
        " \u{2065} ",
        "\u{2065}\u{3164}\u{2800}",
        " \u{3164}\t\u{2800} ",
        "build\u{2065}slot",
    ]
    .into_iter()
    .enumerate()
    {
        code(
            r.acquire(&LeaseRequest {
                reason: Some(reason),
                ..request("holder-a", &format!("idem-blank-{n:04}"), 60)
            }),
            "invalid_reason",
        );
    }
    assert!(r.active("slot-build-01").unwrap().is_none());
}

#[test]
fn a_reason_that_hides_behind_a_format_or_tag_character_is_refused() {
    let c = Case::new();
    let r = &c.registry;
    for (n, reason) in [
        "build\u{E0041}",
        "build\u{E0042}",
        "\u{E0041}",
        "\u{061C}",
        "build\u{FE0F}",
        "\u{180B}",
        "\u{1D173}",
        "\u{E0001}",
        "\u{E0020}",
        "\u{E007F}",
        "\u{FFF0}",
        "\u{1BCA0}",
        "build\u{180F}slot",
        "build\u{FE00}slot",
    ]
    .into_iter()
    .enumerate()
    {
        code(
            r.acquire(&LeaseRequest {
                reason: Some(reason),
                ..request("holder-a", &format!("idem-format-{n:04}"), 60)
            }),
            "invalid_reason",
        );
    }
    assert!(r.active("slot-build-01").unwrap().is_none());
    // Ordinary visible text still passes.
    assert!(
        r.acquire(&LeaseRequest {
            reason: Some("build slot for 构建"),
            ..request("holder-a", "idem-format-ok01", 60)
        })
        .is_ok()
    );
}

#[test]
fn a_forged_or_misderived_terminal_key_is_refused() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-forge-0001", 60))
        .unwrap();
    let ended = r.release(&lease.lease_id, lease.fencing_token).unwrap();
    let id = ended.lease_id.as_str();
    let grant = lease.idempotency_key.clone();
    let real = ended.idempotency_key.clone();
    let good = snapshot(&dir);
    // Rewrite the terminal key in every place it appears, keeping the shape
    // and the binding intact.
    let swap = |v: &mut Value, forged: &str| {
        let term = v["leases"][id]["idempotency_key"]
            .as_str()
            .unwrap()
            .to_owned();
        let binding = v["idempotency"]
            .as_object_mut()
            .unwrap()
            .remove(&term)
            .unwrap();
        v["idempotency"]
            .as_object_mut()
            .unwrap()
            .insert(forged.into(), binding);
        v["leases"][id]["idempotency_key"] = json!(forged);
        v["leases"][id]["keys"] = json!([grant.clone(), forged]);
    };
    for forged in [
        // Shape-valid but never derived.
        format!("term-rel-{}", "0".repeat(32)),
        // Derived with the wrong role.
        terminal_key(id, ended.generation, true, 0),
        // Derived at a later nonce than the first free candidate.
        terminal_key(id, ended.generation, false, 1),
        // Derived for a later generation than the lease reached.
        terminal_key(id, ended.generation + 1, false, 0),
    ] {
        let mut v = good.clone();
        swap(&mut v, &forged);
        restore(&dir, &v);
        code(r.active("slot-build-01"), "invalid_lease_state");
        code(r.lease(id), "invalid_lease_state");
        code(r.verify(id, lease.fencing_token), "invalid_lease_state");
    }
    // The genuine derivation still loads.
    restore(&dir, &good);
    assert_eq!(r.lease(id).unwrap(), ended);
    assert_eq!(r.lease(id).unwrap().idempotency_key, real);
}

#[test]
fn a_binding_chain_that_starts_at_generation_zero_is_refused() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-zero-0001", 60))
        .unwrap();
    let lease = r
        .renew(&lease.lease_id, lease.fencing_token, 120, "idem-zero-0002")
        .unwrap();
    let id = lease.lease_id.as_str();
    let good = snapshot(&dir);
    // A grant bound at generation 0 with the rest of the chain consistent
    // (renewal at 1, lease at 1, anchor at 1) is refused by the lower bound.
    let mut v = good.clone();
    v["idempotency"]["idem-zero-0001"]["generation"] = json!(0);
    v["idempotency"]["idem-zero-0002"]["generation"] = json!(1);
    v["leases"][id]["generation"] = json!(1);
    v["leases"][id]["fencing_token"] = json!(1);
    v["resources"]["slot-build-01"]["generation"] = json!(1);
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    code(r.lease(id), "invalid_lease_state");
    code(
        r.verify(&lease.lease_id, lease.fencing_token),
        "invalid_lease_state",
    );
    // A lone grant bound at generation 0 is refused too.
    let single = LeaseRegistry::open(base.path().join("single")).unwrap();
    let one = single
        .acquire(&request("holder-a", "idem-zero-0003", 60))
        .unwrap();
    let mut v = snapshot(&base.path().join("single"));
    v["idempotency"]["idem-zero-0003"]["generation"] = json!(0);
    restore(&base.path().join("single"), &v);
    code(single.active("slot-build-01"), "invalid_lease_state");
    code(single.lease(&one.lease_id), "invalid_lease_state");
    restore(&dir, &good);
    assert_eq!(r.verify(id, lease.fencing_token).unwrap(), lease);
}

#[test]
fn binding_generations_are_bounded_at_both_ceilings() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-bound-0001", 60))
        .unwrap();
    let key = lease.idempotency_key.clone();
    let id = lease.lease_id.as_str();
    let good = snapshot(&dir);
    let at = |generation: u64| {
        let mut v = good.clone();
        v["resources"]["slot-build-01"]["generation"] = json!(generation);
        v["leases"][id]["generation"] = json!(generation);
        v["leases"][id]["fencing_token"] = json!(generation);
        v["idempotency"][key.as_str()]["generation"] = json!(generation);
        v
    };
    // The last generation an active lease may hold is accepted.
    restore(&dir, &at(MAX_ACTIVE_GENERATION));
    assert_eq!(
        r.verify(&lease.lease_id, MAX_ACTIVE_GENERATION)
            .unwrap()
            .generation,
        MAX_ACTIVE_GENERATION
    );
    // One above it, the contract ceiling itself, and one past the contract
    // ceiling are all refused for a live lease.
    for generation in [
        MAX_ACTIVE_GENERATION + 1,
        MAX_GENERATION,
        MAX_GENERATION + 1,
    ] {
        restore(&dir, &at(generation));
        code(r.active("slot-build-01"), "invalid_lease_state");
        code(r.lease(id), "invalid_lease_state");
        code(r.verify(id, generation), "invalid_lease_state");
    }
    // A binding past the contract ceiling is refused even when the lease and
    // the anchor stay within it.
    let mut v = good.clone();
    v["idempotency"][key.as_str()]["generation"] = json!(MAX_GENERATION + 1);
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    code(r.lease(id), "invalid_lease_state");
    // A terminated lease's terminal binding may sit on MAX_GENERATION, and
    // one past it is refused.
    let mut v = good.clone();
    v["resources"]["slot-build-01"]["generation"] = json!(MAX_ACTIVE_GENERATION);
    v["leases"][id]["generation"] = json!(MAX_ACTIVE_GENERATION);
    v["leases"][id]["fencing_token"] = json!(MAX_ACTIVE_GENERATION);
    v["idempotency"][key.as_str()]["generation"] = json!(MAX_ACTIVE_GENERATION);
    restore(&dir, &v);
    let ended = r.release(id, MAX_ACTIVE_GENERATION).unwrap();
    assert_eq!(ended.generation, MAX_GENERATION);
    let ended_good = snapshot(&dir);
    let term = ended.idempotency_key.clone();
    let mut v = ended_good.clone();
    v["idempotency"][term.as_str()]["generation"] = json!(MAX_GENERATION + 1);
    v["leases"][id]["generation"] = json!(MAX_GENERATION + 1);
    v["leases"][id]["fencing_token"] = json!(MAX_GENERATION + 1);
    v["resources"]["slot-build-01"]["generation"] = json!(MAX_GENERATION + 1);
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    code(r.lease(id), "invalid_lease_state");
    restore(&dir, &ended_good);
    assert_eq!(r.lease(id).unwrap(), ended);
}

#[test]
fn a_lock_file_that_opened_up_is_refused_on_every_path() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-lock-0001", 300))
        .unwrap();
    let lock = dir.join("leases.lock");
    fs::set_permissions(&lock, fs::Permissions::from_mode(0o640)).unwrap();
    code(r.active("slot-build-01"), "unsafe_state_file");
    code(r.lease(&lease.lease_id), "unsafe_state_file");
    code(
        r.verify(&lease.lease_id, lease.fencing_token),
        "unsafe_state_file",
    );
    code(
        r.acquire(&request("holder-b", "idem-lock-0002", 300)),
        "unsafe_state_file",
    );
    code(
        r.renew(&lease.lease_id, lease.fencing_token, 600, "idem-lock-0003"),
        "unsafe_state_file",
    );
    code(
        r.release(&lease.lease_id, lease.fencing_token),
        "unsafe_state_file",
    );
    code(r.revoke(&lease.lease_id), "unsafe_state_file");
    fs::set_permissions(&lock, fs::Permissions::from_mode(0o600)).unwrap();
    assert_eq!(
        r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
        lease
    );
}
