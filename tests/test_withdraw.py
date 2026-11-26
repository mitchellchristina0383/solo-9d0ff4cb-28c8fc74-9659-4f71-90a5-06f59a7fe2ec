"""Withdrawal (ticket recall) behaviour.

Covers:
* provenance-based cleanup including lost-receipt objects;
* ownerReference.uid dependency analysis within one namespace;
* keeping out-of-ticket objects and their transitive owner closure;
* commit-time re-analysis, busy 409, idempotency;
* deactivation surviving retry / identical resubmit / restart;
* atomic failure rollback and by-ticket report queries.
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.restore import _job_lock
from tests.factories import dep_rs_pod


def _uids_by_key(body: dict) -> dict[str, str]:
    return {o["object_key"]: o["target_uid"] for o in body["objects"] if o["target_uid"]}


def _target_keys(client, namespace: str) -> set[tuple[str, str]]:
    rows = client.get("/api/target/objects", params={"namespace": namespace}).json()
    return {(r["kind"], r["name"]) for r in rows}


# --------------------------------------------------------------------------- #
# Basic deletion + report query
# --------------------------------------------------------------------------- #


def test_withdraw_deletes_all_ticket_objects_and_reports_uids(client):
    r = client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-all", "namespace": "shop", "objects": dep_rs_pod()},
    )
    assert r.status_code == 201, r.text
    uids = _uids_by_key(r.json())
    assert len(uids) == 3

    resp = client.post("/api/restore-jobs/wd-all/withdraw")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "withdrawn"
    assert body["withdrawn"] is True
    assert set(body["deleted_uids"]) == set(uids.values())
    assert body["retained_owners"] == []
    assert body["blocking_objects"] == []

    # Simulated target is empty for the namespace.
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []

    # By-ticket report query, both path aliases.
    rep = client.get("/api/restore-jobs/wd-all/withdrawal")
    assert rep.status_code == 200
    report = rep.json()
    assert report["committed"] is True
    assert set(report["deleted_uids"]) == set(uids.values())
    assert client.get("/api/restore-jobs/wd-all/withdraw").status_code == 200
    assert client.get("/api/withdrawals/wd-all").status_code == 200

    # Object audit states carry the deleted UIDs.
    view = client.get("/api/restore-jobs/wd-all").json()
    states = {o["object_key"]: o for o in view["objects"]}
    for key in ("Deployment/web", "ReplicaSet/web-rs", "Pod/web-pod"):
        assert states[key]["status"] == "withdrawn_deleted"
        assert states[key]["target_uid"] == uids[key]


def test_withdraw_includes_actually_created_lost_receipt_object(client):
    payload = {
        "job_id": "wd-lost",
        "namespace": "shop",
        "objects": dep_rs_pod(),
        "faults": [{"object_key": "ReplicaSet/web-rs", "lose_receipt_times": 1}],
    }
    first = client.post("/api/restore-jobs", json=payload)
    assert first.json()["status"] == "incomplete"

    # The receipt-lost ReplicaSet nevertheless exists in the target.
    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    rs_rows = [o for o in target if o["kind"] == "ReplicaSet"]
    assert len(rs_rows) == 1
    real_rs_uid = rs_rows[0]["uid"]
    dep_uid = [o for o in target if o["kind"] == "Deployment"][0]["uid"]

    # Withdraw WITHOUT retry: provenance scan still finds the lost-receipt RS.
    resp = client.post("/api/restore-jobs/wd-lost/withdraw")
    assert resp.status_code == 200, resp.text
    deleted = set(resp.json()["deleted_uids"])
    assert real_rs_uid in deleted
    assert dep_uid in deleted
    # Pod was never created -> no UID to delete.
    assert len(deleted) == 2

    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []

    view = client.get("/api/restore-jobs/wd-lost").json()
    states = {o["object_key"]: o for o in view["objects"]}
    assert states["ReplicaSet/web-rs"]["status"] == "withdrawn_deleted"
    # Real UID discovered from target provenance and backfilled for audit.
    assert states["ReplicaSet/web-rs"]["target_uid"] == real_rs_uid
    assert states["Pod/web-pod"]["status"] == "withdrawn_discarded"


def test_withdraw_unknown_ticket_404(client):
    assert client.post("/api/restore-jobs/nope/withdraw").status_code == 404
    assert client.get("/api/restore-jobs/nope/withdrawal").status_code == 404
    assert client.get("/api/restore-jobs/nope/withdrawal/preview").status_code == 404


def test_get_withdrawal_before_commit_404_with_live_preview(client):
    client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-pre", "namespace": "shop", "objects": dep_rs_pod()},
    )
    r = client.get("/api/restore-jobs/wd-pre/withdrawal")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["preview"]["committed"] is False
    assert len(detail["preview"]["planned_deletion_uids"]) == 3

    preview = client.get("/api/restore-jobs/wd-pre/withdrawal/preview").json()
    assert preview["committed"] is False
    assert len(preview["planned_deletion_uids"]) == 3
    # Preview did not change anything.
    assert len(client.get("/api/target/objects", params={"namespace": "shop"}).json()) == 3


# --------------------------------------------------------------------------- #
# Owner-reference dependency retention
# --------------------------------------------------------------------------- #


def test_external_dependant_retains_owner_but_not_descendants(client):
    r = client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-ext", "namespace": "shop", "objects": dep_rs_pod()},
    )
    uids = _uids_by_key(r.json())

    plant = client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "keeper",
                "namespace": "shop",
                "uid": "keeper-fixed-uid",
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "name": "web",
                        "uid": uids["Deployment/web"],
                    }
                ],
            },
        },
    )
    assert plant.status_code == 201, plant.text

    resp = client.post("/api/restore-jobs/wd-ext/withdraw")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    retained = body["retained_owners"]
    assert [o["uid"] for o in retained] == [uids["Deployment/web"]]
    assert retained[0]["blocked_by_uids"] == ["keeper-fixed-uid"]

    blockers = body["blocking_objects"]
    assert [b["uid"] for b in blockers] == ["keeper-fixed-uid"]
    assert blockers[0]["blocks"] == ["Deployment/web"]

    deleted = set(body["deleted_uids"])
    assert uids["ReplicaSet/web-rs"] in deleted
    assert uids["Pod/web-pod"] in deleted
    assert uids["Deployment/web"] not in deleted

    # Deployment + external keeper remain; RS/Pod are gone even though they
    # live below the retained owner (retention never cascades downward).
    assert _target_keys(client, "shop") == {
        ("Deployment", "web"),
        ("ConfigMap", "keeper"),
    }


def test_external_owner_chain_reaches_ticket_owner(client):
    objects = [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "core", "namespace": "shop", "uid": "src-core"},
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "standalone", "namespace": "shop", "uid": "src-standalone"},
        },
    ]
    body = client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-chain", "namespace": "shop", "objects": objects},
    ).json()
    core_uid = _uids_by_key(body)["ConfigMap/core"]
    standalone_uid = _uids_by_key(body)["ConfigMap/standalone"]

    client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "ext-base",
                "namespace": "shop",
                "uid": "ext-base-uid",
                "ownerReferences": [
                    {"kind": "ConfigMap", "name": "core", "uid": core_uid}
                ],
            },
        },
    )
    client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "ext-top",
                "namespace": "shop",
                "uid": "ext-top-uid",
                "ownerReferences": [
                    {"kind": "ConfigMap", "name": "ext-base", "uid": "ext-base-uid"}
                ],
            },
        },
    )

    resp = client.post("/api/restore-jobs/wd-chain/withdraw")
    assert resp.status_code == 200, resp.text
    report = client.get("/api/restore-jobs/wd-chain/withdrawal").json()

    assert [o["object_key"] for o in report["retained_owners"]] == ["ConfigMap/core"]
    core = report["retained_owners"][0]
    assert set(core["blocked_by_uids"]) == {"ext-base-uid", "ext-top-uid"}

    paths = {p[-2]: p for p in core["reference_paths"]}
    # Path root is the blocker; locate the path that starts at ext-top.
    top_path = next(p for p in core["reference_paths"] if p[0] == "ConfigMap/ext-top")
    assert top_path == [
        "ConfigMap/ext-top",
        "ConfigMap/ext-base",
        "ConfigMap/core",
    ]

    blocker_keys = {b["object_key"] for b in report["blocking_objects"]}
    assert blocker_keys == {"ConfigMap/ext-base", "ConfigMap/ext-top"}

    assert report["deleted_uids"] == [standalone_uid]
    assert _target_keys(client, "shop") == {
        ("ConfigMap", "core"),
        ("ConfigMap", "ext-base"),
        ("ConfigMap", "ext-top"),
    }


def test_reference_to_leaf_retains_full_in_ticket_owner_chain(client):
    body = client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-up", "namespace": "shop", "objects": dep_rs_pod()},
    ).json()
    uids = _uids_by_key(body)

    # An out-of-ticket object points directly at the Pod leaf; walking upward
    # through rewritten ownerReferences must retain RS and Deployment too.
    plant = client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "watcher",
                "namespace": "shop",
                "uid": "watcher-uid",
                "ownerReferences": [
                    {"kind": "Pod", "name": "web-pod", "uid": uids["Pod/web-pod"]}
                ],
            },
        },
    )
    assert plant.status_code == 201

    resp = client.post("/api/restore-jobs/wd-up/withdraw")
    assert resp.status_code == 200
    report = resp.json()["withdrawal"]
    assert set(report["retained_owner_uids"]) == {
        uids["Pod/web-pod"],
        uids["ReplicaSet/web-rs"],
        uids["Deployment/web"],
    }
    assert report["deleted_uids"] == []
    assert len(client.get("/api/target/objects", params={"namespace": "shop"}).json()) == 4


def test_unresolvable_owner_uid_is_not_a_dependency(client):
    client.post(
        "/api/restore-jobs",
        json={
            "job_id": "wd-missing-ref",
            "namespace": "shop",
            "objects": [
                {"apiVersion": "v1", "kind": "ConfigMap",
                 "metadata": {"name": "m", "namespace": "shop", "uid": "src-m"}}
            ],
        },
    )
    client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "ghost",
                "namespace": "shop",
                "ownerReferences": [
                    {"kind": "ConfigMap", "name": "gone", "uid": "does-not-exist"}
                ],
            },
        },
    )
    resp = client.post("/api/restore-jobs/wd-missing-ref/withdraw")
    assert resp.status_code == 200
    report = resp.json()["withdrawal"]
    assert len(report["deleted_uids"]) == 1
    assert report["retained_owners"] == []
    assert report["blocking_objects"] == []
    assert _target_keys(client, "shop") == {("ConfigMap", "ghost")}


def test_other_ticket_object_counts_as_external_and_survives(client):
    cm = lambda jid, name: {  # noqa: E731
        "job_id": jid,
        "namespace": "shop",
        "objects": [
            {"apiVersion": "v1", "kind": "ConfigMap",
             "metadata": {"name": name, "namespace": "shop", "uid": f"src-{name}"}}
        ],
    }
    client.post("/api/restore-jobs", json=cm("wd-a", "a-obj"))
    client.post("/api/restore-jobs", json=cm("wd-b", "b-obj"))

    resp = client.post("/api/restore-jobs/wd-a/withdraw")
    assert resp.status_code == 200
    assert _target_keys(client, "shop") == {("ConfigMap", "b-obj")}
    report = resp.json()["withdrawal"]
    assert report["summary"]["external_objects_in_namespace"] == 1


def test_other_namespace_restores_and_objects_are_unaffected(client):
    client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-ns-a", "namespace": "alpha",
              "objects": dep_rs_pod(prefix="a", namespace="alpha")},
    )
    client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-ns-b", "namespace": "beta",
              "objects": dep_rs_pod(prefix="b", namespace="beta")},
    )

    assert client.post("/api/restore-jobs/wd-ns-a/withdraw").status_code == 200
    assert client.get("/api/target/objects", params={"namespace": "alpha"}).json() == []
    beta = client.get("/api/target/objects", params={"namespace": "beta"}).json()
    assert len(beta) == 3

    # The other namespace ticket still retries/completes normally.
    again = client.post("/api/restore-jobs/wd-ns-b/retry")
    assert again.status_code == 200
    assert again.json()["status"] == "completed"
    assert len(client.get("/api/target/objects", params={"namespace": "beta"}).json()) == 3


def test_commit_time_references_beat_earlier_preview(client):
    body = client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-late", "namespace": "shop", "objects": dep_rs_pod()},
    ).json()
    uids = _uids_by_key(body)

    preview = client.get("/api/restore-jobs/wd-late/withdrawal/preview").json()
    assert len(preview["planned_deletion_uids"]) == 3

    # Reference appears AFTER analysis but BEFORE the withdrawal commit.
    client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "late-keeper",
                "namespace": "shop",
                "ownerReferences": [
                    {"kind": "Deployment", "name": "web",
                     "uid": uids["Deployment/web"]}
                ],
            },
        },
    )

    resp = client.post("/api/restore-jobs/wd-late/withdraw")
    assert resp.status_code == 200
    report = resp.json()["withdrawal"]
    assert [o["uid"] for o in report["retained_owners"]] == [uids["Deployment/web"]]
    assert uids["Deployment/web"] not in report["deleted_uids"]
    assert len(report["deleted_uids"]) == 2


# --------------------------------------------------------------------------- #
# Concurrency: busy -> 409, preview stays available
# --------------------------------------------------------------------------- #


def test_withdraw_409_while_ticket_lock_held_and_preview_reports_it(client):
    client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-busy-lock", "namespace": "shop", "objects": dep_rs_pod()},
    )
    lock = _job_lock("wd-busy-lock")
    lock.acquire()
    try:
        preview = client.get("/api/restore-jobs/wd-busy-lock/withdrawal/preview").json()
        assert preview["restore_in_progress"] is True

        resp = client.post("/api/restore-jobs/wd-busy-lock/withdraw")
        assert resp.status_code == 409, resp.text
    finally:
        lock.release()

    assert client.post("/api/restore-jobs/wd-busy-lock/withdraw").status_code == 200


def test_withdraw_409_when_persisted_status_is_running(client):
    client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-busy-db", "namespace": "shop",
              "auto_run": False, "objects": dep_rs_pod()},
    )
    client.app.state.store.set_job_status("wd-busy-db", "running")

    resp = client.post("/api/restore-jobs/wd-busy-db/withdraw")
    assert resp.status_code == 409
    # State untouched by the rejected withdrawal.
    assert client.get("/api/restore-jobs/wd-busy-db").json()["status"] == "running"


# --------------------------------------------------------------------------- #
# Deactivation: retry / resubmit / restart cannot recreate
# --------------------------------------------------------------------------- #


def test_retry_after_withdraw_returns_withdrawn_and_does_not_recreate(client):
    payload = {"job_id": "wd-retry", "namespace": "shop", "objects": dep_rs_pod()}
    client.post("/api/restore-jobs", json=payload)
    assert client.post("/api/restore-jobs/wd-retry/withdraw").status_code == 200
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []

    r = client.post("/api/restore-jobs/wd-retry/retry")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "withdrawn"
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []

    # Idempotent second withdrawal.
    again = client.post("/api/restore-jobs/wd-retry/withdraw")
    assert again.status_code == 200
    assert again.json()["status"] == "withdrawn"
    assert again.json()["idempotent"] is True
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []


def test_identical_resubmit_after_withdraw_does_not_recreate(client):
    payload = {"job_id": "wd-repost", "namespace": "shop", "objects": dep_rs_pod()}
    client.post("/api/restore-jobs", json=payload)
    client.post("/api/restore-jobs/wd-repost/withdraw")
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []

    r = client.post("/api/restore-jobs", json=payload)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "withdrawn"
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []

    # A different body on the same ticket is still a 409 conflict.
    other = dict(payload)
    other["objects"] = [
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "different", "namespace": "shop"}}
    ]
    assert client.post("/api/restore-jobs", json=other).status_code == 409


def test_restart_does_not_revive_withdrawn_ticket(db_path):
    app1 = create_app(db_path, resume_stale=False)
    with TestClient(app1) as c1:
        c1.post(
            "/api/restore-jobs",
            json={"job_id": "wd-restart", "namespace": "shop", "objects": dep_rs_pod()},
        )
        assert c1.post("/api/restore-jobs/wd-restart/withdraw").status_code == 200
        assert c1.get("/api/target/objects").json() == []

    # New process/container on the same SQLite volume, with stale resume on.
    app2 = create_app(db_path, resume_stale=True)
    with TestClient(app2) as c2:
        time.sleep(0.15)
        body = c2.get("/api/restore-jobs/wd-restart").json()
        assert body["status"] == "withdrawn"
        assert c2.get("/api/target/objects").json() == []

        rep = c2.get("/api/restore-jobs/wd-restart/withdrawal")
        assert rep.status_code == 200
        assert len(rep.json()["deleted_uids"]) == 3

        r = c2.post("/api/restore-jobs/wd-restart/retry")
        assert r.json()["status"] == "withdrawn"
        assert c2.get("/api/target/objects").json() == []


# --------------------------------------------------------------------------- #
# Atomic commit failure
# --------------------------------------------------------------------------- #


def test_commit_failure_rolls_back_delete_and_deactivation(client):
    client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-atomic", "namespace": "shop", "objects": dep_rs_pod()},
    )
    store = client.app.state.store

    # Force the withdrawal-report INSERT to hit a primary-key conflict after
    # the target DELETEs and job UPDATE were executed in the same txn.
    with store._lock:
        store._conn.execute(
            """INSERT INTO withdrawals(job_id, namespace, report, deleted_count, created_at)
               VALUES (?,?,?,?,?)""",
            ("wd-atomic", "shop", "{}", 0, "2026-01-01T00:00:00Z"),
        )
        store._conn.commit()

    r = client.post("/api/restore-jobs/wd-atomic/withdraw")
    assert r.status_code == 500, r.text

    # Both sides retain their original state.
    job = client.get("/api/restore-jobs/wd-atomic").json()
    assert job["status"] == "completed"
    assert len(client.get("/api/target/objects", params={"namespace": "shop"}).json()) == 3
    states = {o["object_key"]: o["status"] for o in job["objects"]}
    assert all(s == "created" for s in states.values()), states

    # Remove the forced conflict; withdrawal now commits cleanly.
    with store._lock:
        store._conn.execute("DELETE FROM withdrawals WHERE job_id=?", ("wd-atomic",))
        store._conn.commit()
    assert client.post("/api/restore-jobs/wd-atomic/withdraw").status_code == 200
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []


def test_pending_ticket_can_be_withdrawn_without_objects(client):
    r = client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-pending", "namespace": "shop",
              "auto_run": False, "objects": dep_rs_pod()},
    )
    assert r.status_code == 201 and r.json()["status"] == "pending"

    resp = client.post("/api/restore-jobs/wd-pending/withdraw")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "withdrawn"
    assert body["withdrawal"]["deleted_uids"] == []
    states = {o["object_key"]: o["status"] for o in body["objects"]}
    assert set(states.values()) == {"withdrawn_discarded"}
    assert client.get("/api/target/objects", params={"namespace": "shop"}).json() == []


def test_owner_uid_in_other_namespace_does_not_retain(client):
    body = client.post(
        "/api/restore-jobs",
        json={"job_id": "wd-cross-ref", "namespace": "alpha",
              "objects": dep_rs_pod(prefix="a", namespace="alpha")},
    ).json()
    dep_uid = _uids_by_key(body)["Deployment/a"]

    # Object in beta carries an ownerReference UID of alpha's Deployment.
    # Dependency judgement is strictly same-namespace, so it must not retain.
    plant = client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "beta-ref",
                "namespace": "beta",
                "ownerReferences": [
                    {"kind": "Deployment", "name": "a", "uid": dep_uid}
                ],
            },
        },
    )
    assert plant.status_code == 201

    resp = client.post("/api/restore-jobs/wd-cross-ref/withdraw")
    assert resp.status_code == 200
    report = resp.json()["withdrawal"]
    assert len(report["deleted_uids"]) == 3
    assert report["retained_owners"] == []
    # beta object is out of the withdrawal namespace and untouched.
    beta = client.get("/api/target/objects", params={"namespace": "beta"}).json()
    assert [o["name"] for o in beta] == ["beta-ref"]
    assert client.get("/api/target/objects", params={"namespace": "alpha"}).json() == []


# --------------------------------------------------------------------------- #
# One-click demo scenario
# --------------------------------------------------------------------------- #


def test_demo_scenario_end_to_end(client):
    r = client.post("/api/demo/withdrawal-scenario")
    assert r.status_code == 201, r.text
    setup = r.json()
    job_id = setup["job_id"]
    namespace = setup["namespace"]

    preview = setup["preview"]
    assert preview["summary"]["deleted"] == 4
    assert preview["summary"]["retained_owners"] == 2
    assert preview["summary"]["blocking_objects"] == 3

    wd = client.post(f"/api/restore-jobs/{job_id}/withdraw")
    assert wd.status_code == 200, wd.text
    report = wd.json()["withdrawal"]
    assert len(report["deleted_uids"]) == 4
    assert len(report["retained_owners"]) == 2
    assert len(report["blocking_objects"]) == 3

    remaining = client.get("/api/target/objects", params={"namespace": namespace}).json()
    assert len(remaining) == 5  # 2 retained ticket owners + 3 external objects

    # Retry keeps the result stable.
    client.post(f"/api/restore-jobs/{job_id}/retry")
    remaining2 = client.get("/api/target/objects", params={"namespace": namespace}).json()
    assert len(remaining2) == 5
