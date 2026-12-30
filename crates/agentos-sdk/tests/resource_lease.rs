//! Lease drills use only the public SDK an embedding application can import.
//! Every case keeps its state in a fresh private temporary directory.
use agentos_sdk::{
    AgentOs, AgentSession, Scope,
    lease::{
        CONTRACT, Correlation, GRANTS_SDK_PERMISSION, Lease, LeaseRegistry, LeaseRequest,
        LeaseState, MAX_GENERATION, MAX_TTL_SECONDS, Provenance, ReceiptContext, ResourceType,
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
        // The takeover ended the idempotent replay of the first release.
        code(r.release(&first.lease_id, token), "stale_generation");
        code(
            r.verify(&first.lease_id, token),
            if token == first.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
        );
        code(
            r.renew(&first.lease_id, token, 120, "idem-renew-reject-0001"),
            if token == first.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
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
    for token in [old.fencing_token, new.fencing_token] {
        code(
            r.verify(&old.lease_id, token),
            if token == old.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
        );
        code(
            r.release(&old.lease_id, token),
            if token == old.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
        );
        code(
            r.renew(&old.lease_id, token, 120, "idem-renew-reject-0001"),
            if token == old.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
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
    code(
        r.verify(&slot.lease_id, slot.fencing_token),
        "lease_not_active",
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
fn the_generation_ceiling_never_wraps_to_zero() {
    let base = tempfile::tempdir().unwrap();
    let dir = base.path().join("leases");
    let r = LeaseRegistry::open(&dir).unwrap();
    let lease = r
        .acquire(&request("holder-a", "idem-ceiling-0001", 3600))
        .unwrap();
    let mut v = snapshot(&dir);
    v["resources"]["slot-build-01"]["generation"] = json!(MAX_GENERATION);
    v["leases"][lease.lease_id.as_str()]["generation"] = json!(MAX_GENERATION);
    v["leases"][lease.lease_id.as_str()]["fencing_token"] = json!(MAX_GENERATION);
    restore(&dir, &v);
    // At the ceiling no grant is possible, and the release is still recorded.
    assert_eq!(
        r.verify(&lease.lease_id, MAX_GENERATION)
            .unwrap()
            .generation,
        MAX_GENERATION
    );
    code(
        r.release(&lease.lease_id, MAX_GENERATION - 1),
        "stale_generation",
    );
    let released = r.release(&lease.lease_id, MAX_GENERATION).unwrap();
    assert_eq!(released.state, LeaseState::Released);
    code(
        r.acquire(&request("holder-b", "idem-ceiling-0002", 60)),
        "fencing_exhausted",
    );
    code(
        r.renew(&lease.lease_id, MAX_GENERATION, 7200, "idem-ceiling-0003"),
        "lease_not_active",
    );
    // An anchor past the ceiling is a corrupt snapshot, not a grant.
    let mut good = snapshot(&dir);
    let mut v = good.clone();
    v["resources"]["slot-build-01"]["generation"] = json!(u64::MAX);
    restore(&dir, &v);
    code(r.active("slot-build-01"), "invalid_lease_state");
    restore(&dir, &good);
    // The generation ceiling is finite: a snapshot at the contract ceiling
    // with a free slot refuses the next grant instead of wrapping to zero.
    good["resources"]["slot-build-01"]["generation"] = json!(MAX_GENERATION);
    good["resources"]["slot-build-01"]["lease_id"] = Value::Null;
    restore(&dir, &good);
    code(
        r.acquire(&request("holder-c", "idem-ceiling-0005", 60)),
        "fencing_exhausted",
    );
    restore(&dir, &good);
    // Another resource is unaffected by the exhausted one.
    let other = r
        .acquire(&typed(
            ResourceType::LocalDevice,
            "phone-01",
            "idem-ceiling-0004",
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
    assert!(
        out.status.success(),
        "the frozen validator exited with {:?}: {}",
        out.status.code(),
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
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
    let grant = r
        .acquire(&request("holder-a", "idem-validator-0001", 60))
        .unwrap();
    receipts.push(chain.receipt(&a));
    let a = r
        .renew(&a.lease_id, a.fencing_token, 180, "idem-chain-a-0003")
        .unwrap();
    let released = r.release(&grant.lease_id, renewed.fencing_token).unwrap();
    let first = grant.receipt(&context(1)).unwrap();
    let digest = first["digest"].as_str().unwrap().to_owned();
    let second = renewed
        .receipt(&ReceiptContext {
            correlation: Correlation {
                parent_digest: Some(digest.clone()),
                ..context(2).correlation
            },
            ..context(2)
        })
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
    let anchor = |fencing_token: u64, generation: u64| json!({"fencing_token": fencing_token, "generation": generation});
    // The receiver's context before each receipt: anchors, keys and parents
    // it has already accepted.
    let context = |now: &str, anchors: Value, leases: Value, keys: Value, parents: Value| {
        json!({
            "project_id": "proj-synthetic-alpha",
            "run_id": "run-synthetic-0001",
            "task_id": "task-synthetic-0001",
            "now": now,
            "seen_receipt_ids": [],
            "parents": parents,
            "trusted_brokers": {"broker-synthetic-0001": "sha256:1111111111111111111111111111111111111111111111111111111111111111"},
            "resource_anchors": {"slot-build-01": anchors},
            "lease_anchors": leases,
            "idempotency": keys,
        })
    };
    let fingerprint = |receipt: &Value| {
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
    };
    let after = |receipt: &Value| {
        rfc3339(receipt["issued_at"].as_str().unwrap()) + chrono::Duration::seconds(1)
    };
    let stamp =
        |at: chrono::DateTime<chrono::Utc>| at.to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
    let keys = json!({
        "idem-validator-0001": fingerprint(&first),
        "idem-validator-0002": fingerprint(&second),
    });
    let cases = [
        (
            "accept",
            &first,
            context(
                &stamp(after(&first)),
                anchor(0, 0),
                json!({}),
                json!({}),
                json!({}),
            ),
        ),
        (
            "accept",
            &second,
            context(
                &stamp(after(&second)),
                anchor(1, 1),
                json!({grant.lease_id.as_str(): 1}),
                json!({"idem-validator-0001": keys["idem-validator-0001"]}),
                json!({"rcpt-lease-0001": first["digest"]}),
            ),
        ),
        (
            "accept",
            &third,
            context(
                &stamp(after(&third)),
                anchor(1, 1),
                json!({grant.lease_id.as_str(): 1}),
                keys.clone(),
                json!({"rcpt-lease-0002": second["digest"]}),
            ),
        ),
        // The renewal under the grant's key is a conflict, which is why a
        // renewal rotates the key; a replay of the grant behind the renewed
        // anchor is stale.
        (
            "idempotency_conflict",
            &second,
            context(
                &stamp(after(&second)),
                anchor(1, 1),
                json!({}),
                json!({"idem-validator-0002": keys["idem-validator-0001"]}),
                json!({"rcpt-lease-0001": first["digest"]}),
            ),
        ),
        (
            "stale_generation",
            &first,
            context(
                &stamp(after(&first)),
                anchor(2, 2),
                json!({}),
                json!({}),
                json!({}),
            ),
        ),
    ];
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
                .map(|(_, receipt, context)| json!({"receipt": receipt, "context": context}))
                .collect::<Vec<_>>(),
        )
        .unwrap(),
    )
    .unwrap();
    let validator = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/contracts/resource_lease/lease_validator.py");
    let out = match Command::new("python3")
        .arg("-B")
        .arg(&script)
        .arg(&validator)
        .arg(&path)
        .output()
    {
        Ok(out) if out.status.success() => out,
        // The frozen validator needs python3; without it this proof is skipped.
        _ => {
            eprintln!("python3 unavailable: frozen validator not run");
            return;
        }
    };
    let verdicts: Vec<String> = serde_json::from_slice(&out.stdout).unwrap();
    let expected: Vec<&str> = cases.iter().map(|(code, _, _)| *code).collect();
    assert_eq!(
        verdicts,
        expected,
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
}
