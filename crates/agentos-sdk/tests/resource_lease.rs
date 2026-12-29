//! Lease drills use only the public SDK an embedding application can import.
//! Every case keeps its state in a fresh private temporary directory.
use agentos_sdk::{
    AgentOs, AgentSession, Scope,
    lease::{
        CONTRACT, Correlation, GRANTS_SDK_PERMISSION, LeaseRegistry, LeaseRequest, LeaseState,
        MAX_TTL_SECONDS, Provenance, ReceiptContext, ResourceType,
    },
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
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
                        let holder = registry
                            .active(ResourceType::LocalBuildSlot, "slot-build-01")
                            .unwrap()
                            .unwrap();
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
                        .active(ResourceType::LocalBuildSlot, "slot-build-01")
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
    // Every grant is distinct, and tokens are the unbroken 1..=N sequence.
    let total = CONTENDERS * TURNS;
    let mut tokens: Vec<_> = granted.iter().map(|g| g.1).collect();
    tokens.sort_unstable();
    assert_eq!(tokens, (1..=total as u64).collect::<Vec<_>>());
    assert!(granted.iter().all(|g| g.1 == g.2));
    let ids: std::collections::BTreeSet<_> = granted.iter().map(|g| g.0.as_str()).collect();
    assert_eq!(ids.len(), total);
    assert!(
        c.registry
            .active(ResourceType::LocalBuildSlot, "slot-build-01")
            .unwrap()
            .is_none()
    );
    // A different resource type never contends with the build slot.
    let sim = c
        .registry
        .acquire(&LeaseRequest {
            resource_type: ResourceType::LocalSimulator,
            resource_id: "slot-build-01",
            ..request("holder-sim", "idem-simulator-01", 60)
        })
        .unwrap();
    assert_eq!(sim.generation, 1);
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
    assert!(
        r.active(ResourceType::LocalBuildSlot, "slot-build-01")
            .unwrap()
            .is_none()
    );

    let second = r
        .acquire(&request("holder-b", "idem-second-0002", 60))
        .unwrap();
    assert_eq!((second.fencing_token, second.generation), (2, 2));
    // The old holder replays release, verify and renew with its own and with
    // guessed tokens: the new lease is untouched every time.
    for token in [first.fencing_token, second.fencing_token, 0, u64::MAX] {
        let before = r.lease(&second.lease_id).unwrap();
        if token == first.fencing_token {
            assert_eq!(r.release(&first.lease_id, token).unwrap(), released);
        } else {
            code(r.release(&first.lease_id, token), "stale_generation");
        }
        code(
            r.verify(&first.lease_id, token),
            if token == first.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
        );
        code(
            r.renew(&first.lease_id, token, 120),
            if token == first.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
        );
        assert_eq!(r.lease(&second.lease_id).unwrap(), before);
        assert_eq!(
            r.active(ResourceType::LocalBuildSlot, "slot-build-01")
                .unwrap(),
            Some(second.clone())
        );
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
        r.renew(&second.lease_id, first.fencing_token, 120),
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
        r.renew(&old.lease_id, old.fencing_token, 60),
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
    assert!(
        r.active(ResourceType::LocalBuildSlot, "slot-build-01")
            .unwrap()
            .is_none()
    );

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
            r.renew(&old.lease_id, token, 120),
            if token == old.fencing_token {
                "lease_not_active"
            } else {
                "stale_generation"
            },
        );
        assert_eq!(
            r.active(ResourceType::LocalBuildSlot, "slot-build-01")
                .unwrap(),
            Some(new.clone())
        );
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
    assert!(
        r.active(ResourceType::LocalBuildSlot, "slot-build-01")
            .unwrap()
            .is_none()
    );
    code(
        r.verify(&first.lease_id, first.fencing_token),
        "lease_not_active",
    );
    code(
        r.renew(&first.lease_id, first.fencing_token, 7200),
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
    assert_eq!(second.generation, 2);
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
        r.renew(&first.lease_id, second.fencing_token, 7200),
        "stale_generation",
    );
    assert_eq!(r.lease(&first.lease_id).unwrap(), revoked);
    assert_eq!(
        r.active(ResourceType::LocalBuildSlot, "slot-build-01")
            .unwrap(),
        Some(second.clone())
    );
    assert_eq!(
        r.revoke(&second.lease_id).unwrap().state,
        LeaseState::Revoked
    );
    assert_eq!(
        r.acquire(&request("holder-c", "idem-after-revoke-0003", 3600))
            .unwrap()
            .generation,
        3
    );
}

#[test]
fn only_the_holder_extends_a_live_lease_within_the_ttl_bound() {
    let c = Case::new();
    let r = &c.registry;
    let lease = r
        .acquire(&request("holder-a", "idem-renew-00001", 60))
        .unwrap();
    code(
        r.renew(&lease.lease_id, lease.fencing_token, 0),
        "invalid_ttl",
    );
    code(
        r.renew(&lease.lease_id, lease.fencing_token, MAX_TTL_SECONDS + 1),
        "invalid_ttl",
    );
    code(
        r.renew(&lease.lease_id, lease.fencing_token, 60),
        "invalid_ttl",
    );
    code(
        r.renew(&lease.lease_id, lease.fencing_token, 30),
        "invalid_ttl",
    );
    code(
        r.renew(&lease.lease_id, lease.fencing_token - 1, 120),
        "stale_generation",
    );
    let renewed = r.renew(&lease.lease_id, lease.fencing_token, 120).unwrap();
    assert_eq!(
        (renewed.ttl_seconds, renewed.fencing_token, renewed.state),
        (120, lease.fencing_token, LeaseState::Active)
    );
    assert_eq!(renewed.acquired_at, lease.acquired_at);
    assert_eq!(
        rfc3339(&renewed.acquired_at) + chrono::Duration::seconds(120),
        renewed.expires_at().unwrap()
    );
    let longest = r
        .renew(&lease.lease_id, lease.fencing_token, MAX_TTL_SECONDS)
        .unwrap();
    assert_eq!(longest.ttl_seconds, MAX_TTL_SECONDS);
    assert_eq!(
        r.verify(&lease.lease_id, lease.fencing_token).unwrap(),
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
    assert_eq!(
        r.active(ResourceType::LocalBuildSlot, "slot-build-01")
            .unwrap(),
        Some(lease.clone())
    );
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
        assert_eq!(
            r.active(ResourceType::LocalBuildSlot, "slot-build-01")
                .unwrap(),
            Some(lease.clone())
        );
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
        code(
            r.active(ResourceType::LocalBuildSlot, resource_id),
            "invalid_resource_id",
        );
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
    assert!(
        r.active(ResourceType::LocalBuildSlot, "slot-build-01")
            .unwrap()
            .is_none()
    );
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
            ..ok.provenance.clone()
        },
        ..ok.clone()
    };
    assert!(active.receipt(&policy).is_ok());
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
        2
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
    code(
        r.active(ResourceType::LocalBuildSlot, "slot-build-01"),
        "sdk_permission_claim",
    );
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
