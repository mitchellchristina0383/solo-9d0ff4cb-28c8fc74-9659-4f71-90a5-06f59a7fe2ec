#!/usr/bin/env python3
"""Real-process end-to-end check.

Starts uvicorn twice against the same SQLite file (simulating a container
restart) and verifies over real HTTP:

  1. lost create receipt -> ticket incomplete -> retry adopts by provenance,
     child gets the confirmed new owner UID;
  2. foreign same kind/name -> conflict + subtree skip, independent branch ok;
  3. every ticket/UID is queryable by ticket number;
  4. after process restart state survives, a pending ticket can continue, and
     a stale 'running' ticket is automatically resumed on startup.

Run:  /tmp/venv/bin/python scripts/e2e_check.py
(or any python with fastapi + uvicorn + httpx installed)
"""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.schemas import COLLISION_JOB_EXAMPLE, FOREIGN_OBJECT_EXAMPLE, SHOP_EXAMPLE  # noqa: E402
from tests.factories import dep_rs_pod, status_map  # noqa: E402

PORT = int(os.environ.get("E2E_PORT", "8011"))
BASE_URL = f"http://127.0.0.1:{PORT}"

PASS = "\033[32mPASS\033[0m"
FAIL = "\033[31mFAIL\033[0m"


def check(cond: bool, label: str) -> None:
    if not cond:
        print(f"  [{FAIL}] {label}")
        raise AssertionError(label)
    print(f"  [{PASS}] {label}")


class UvicornServer:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        env = {
            **os.environ,
            "RESTORE_DB_PATH": str(self.db_path),
            "PYTHONUNBUFFERED": "1",
        }
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(PORT),
                "--log-level",
                "warning",
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + 20
        last_err = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                out = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"uvicorn exited early:\n{out[-3000:]}")
            try:
                r = httpx.get(f"{BASE_URL}/healthz", timeout=1)
                if r.status_code == 200:
                    return
            except Exception as exc:  # noqa: BLE001
                last_err = exc
            time.sleep(0.25)
        raise RuntimeError(f"server did not become healthy: {last_err}")

    def stop(self) -> None:
        assert self.proc is not None
        self.proc.send_signal(signal.SIGTERM)
        try:
            out = self.proc.wait(timeout=10)
            _ = out
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)


def wait_job(client: httpx.Client, job_id: str, timeout: float = 8) -> dict:
    deadline = time.time() + timeout
    body = {}
    while time.time() < deadline:
        body = client.get(f"/api/restore-jobs/{job_id}").json()
        if body["status"] in ("completed", "completed_with_conflicts", "incomplete"):
            return body
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} stuck: {body.get('status')}")


def phase_lost_receipt(client: httpx.Client) -> str:
    print("\n=== Scenario A: create receipt lost, then retry same ticket ===")
    r = client.post("/api/restore-jobs", json=SHOP_EXAMPLE, timeout=10)
    check(r.status_code == 201, "POST /api/restore-jobs -> 201")
    body = r.json()
    check(body["status"] == "incomplete", f"first pass is incomplete (got {body['status']})")
    st = status_map(body)
    check(st["ReplicaSet/web-7d9f6b8c5"]["status"] == "receipt_lost", "ReplicaSet marked receipt_lost")
    check(st["ReplicaSet/web-7d9f6b8c5"]["target_uid"] is None, "lost receipt leaves UID unconfirmed")
    check(st["Pod/web-7d9f6b8c5-abcde"]["status"] == "waiting_owner", "Pod waits for owner UID")
    check(st["Deployment/web"]["status"] == "created", "Deployment (owner root) created")
    check(st["ConfigMap/shop-config"]["status"] == "created", "independent ConfigMap created")

    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    rs = [o for o in target if o["kind"] == "ReplicaSet" and o["name"] == "web-7d9f6b8c5"]
    check(len(rs) == 1, "target actually persisted the ReplicaSet despite lost receipt")
    real_rs_uid = rs[0]["uid"]

    r = client.post("/api/restore-jobs/restore-demo-0001/retry", timeout=10)
    check(r.status_code == 200, "retry ticket -> 200")
    body = wait_job(client, "restore-demo-0001")
    check(body["status"] == "completed", f"retry completes (got {body['status']})")
    st = status_map(body)
    check(st["ReplicaSet/web-7d9f6b8c5"]["status"] == "adopted", "ReplicaSet reclaimed as adopted")
    check(st["ReplicaSet/web-7d9f6b8c5"]["target_uid"] == real_rs_uid, "adopted UID matches target object")
    check(st["ReplicaSet/web-7d9f6b8c5"]["attempts"] == 1, "only one create call was ever made")
    check(st["Pod/web-7d9f6b8c5-abcde"]["status"] == "created", "Pod created after owner UID confirmed")

    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    rs_list = [o for o in target if o["kind"] == "ReplicaSet" and o["name"] == "web-7d9f6b8c5"]
    check(len(rs_list) == 1, "no duplicate ReplicaSet after retry")
    pod = [o for o in target if o["kind"] == "Pod"][0]
    ref_uid = pod["manifest"]["metadata"]["ownerReferences"][0]["uid"]
    check(ref_uid == real_rs_uid, "Pod ownerReference rewritten to the NEW ReplicaSet UID")
    dep_uid = st["Deployment/web"]["target_uid"]
    rs_ref = rs_list[0]["manifest"]["metadata"]["ownerReferences"][0]["uid"]
    check(rs_ref == dep_uid, "ReplicaSet ownerReference rewritten to the NEW Deployment UID")
    check(pod["manifest"]["spec"]["containers"][0]["image"] == "nginx:1.27", "object spec preserved")
    return real_rs_uid


def phase_collision(client: httpx.Client) -> None:
    print("\n=== Scenario B: foreign same-kind/same-name collision ===")
    r = client.post("/api/target/objects", json=FOREIGN_OBJECT_EXAMPLE)
    check(r.status_code == 201, "planted foreign ConfigMap/shared-config")

    r = client.post("/api/restore-jobs", json=COLLISION_JOB_EXAMPLE, timeout=10)
    check(r.status_code == 201, "collision ticket opened")
    body = r.json()
    check(body["status"] == "completed_with_conflicts", f"job completed_with_conflicts (got {body['status']})")
    st = status_map(body)
    check(st["ConfigMap/shared-config"]["status"] == "conflict", "shared-config reported conflict")
    check("foreign-fixed-uid" in (st["ConfigMap/shared-config"]["message"] or ""), "conflict message names foreign UID")
    check(st["ConfigMap/shared-child"]["status"] == "skipped_conflict", "direct child skipped")
    check(st["ConfigMap/independent-config"]["status"] == "created", "independent branch restored")

    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    names = {o["name"] for o in target if o["kind"] == "ConfigMap"}
    check("shared-child" not in names, "conflict descendant was never created")
    check("independent-config" in names, "independent ConfigMap exists")
    foreign = [o for o in target if o["name"] == "shared-config"][0]
    check(foreign["uid"] == "foreign-fixed-uid", "foreign object left untouched")


def phase_withdraw(client: httpx.Client) -> None:
    print("\n=== Scenario D: withdraw wrong-backup ticket with dependency retention ===")
    ns = "cleanup"
    objects = dep_rs_pod(prefix="clean", namespace=ns)
    objects.append(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "lost-cm", "namespace": ns, "uid": "src-lost-cm"},
            "data": {"note": "receipt lost once, target row still committed"},
        }
    )
    jid = "withdraw-e2e-0001"
    r = client.post(
        "/api/restore-jobs",
        json={
            "job_id": jid,
            "namespace": ns,
            "objects": objects,
            "faults": [{"object_key": "ConfigMap/lost-cm", "lose_receipt_times": 1}],
        },
        timeout=10,
    )
    check(r.status_code == 201, "withdraw scenario ticket opened")
    check(r.json()["status"] == "incomplete", "ticket incomplete due to one lost receipt")

    view = client.get(f"/api/restore-jobs/{jid}").json()
    st = status_map(view)
    dep_uid = st["Deployment/clean"]["target_uid"]
    rs_uid = st["ReplicaSet/clean-rs"]["target_uid"]
    pod_uid = st["Pod/clean-pod"]["target_uid"]
    check(bool(dep_uid and rs_uid and pod_uid), "Deployment/RS/Pod confirmed UIDs")

    target = client.get("/api/target/objects", params={"namespace": ns}).json()
    lost_rows = [o for o in target if o["name"] == "lost-cm"]
    check(len(lost_rows) == 1, "lost-receipt ConfigMap really exists in target")
    lost_uid = lost_rows[0]["uid"]
    check(len(target) == 4, f"target has dep/rs/pod + lost-cm row, expected 4, got {len(target)}")

    # Out-of-ticket object depending on the restored Deployment.
    r = client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "ext-keeper",
                "namespace": ns,
                "uid": "ext-keeper-e2e-uid",
                "ownerReferences": [
                    {"kind": "Deployment", "name": "clean", "uid": dep_uid}
                ],
            },
        },
    )
    check(r.status_code == 201, "planted out-of-ticket dependant ext-keeper")

    preview = client.get(f"/api/restore-jobs/{jid}/withdrawal/preview").json()
    check(set(preview["planned_deletion_uids"]) == {rs_uid, pod_uid, lost_uid},
          "preview would delete RS, Pod and the lost ConfigMap")
    check([o["uid"] for o in preview["retained_owners"]] == [dep_uid],
          "preview retains referenced Deployment")

    r = client.post(f"/api/restore-jobs/{jid}/withdraw", timeout=10)
    check(r.status_code == 200, "POST withdraw -> 200")
    body = r.json()
    check(body["status"] == "withdrawn", "ticket status is withdrawn")
    report = body["withdrawal"]
    check(set(report["deleted_uids"]) == {rs_uid, pod_uid, lost_uid},
          "deleted UIDs include the lost-receipt object's real UID")
    check([o["uid"] for o in report["retained_owners"]] == [dep_uid],
          "retained owner is the Deployment")
    check([b["uid"] for b in report["blocking_objects"]] == ["ext-keeper-e2e-uid"],
          "blocking object ext-keeper reported")

    rows = client.get("/api/target/objects", params={"namespace": ns}).json()
    keys = {(o["kind"], o["name"]) for o in rows}
    check(keys == {("Deployment", "clean"), ("ConfigMap", "ext-keeper")},
          f"only retained owner + external blocker survive, got {keys}")

    rep = client.get(f"/api/restore-jobs/{jid}/withdrawal")
    check(rep.status_code == 200 and len(rep.json()["deleted_uids"]) == 3,
          "withdrawal report queryable by ticket number")

    r = client.post(f"/api/restore-jobs/{jid}/retry")
    check(r.status_code == 200 and r.json()["status"] == "withdrawn",
          "retry after withdrawal returns withdrawn and does not run")
    rows = client.get("/api/target/objects", params={"namespace": ns}).json()
    check(len(rows) == 2, "retry did not recreate deleted objects")


def phase_pending_tickets(client: httpx.Client) -> None:
    print("\n=== Scenario C: tickets that must survive a restart ===")
    r = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "pending-after-restart",
            "namespace": "warehouse",
            "auto_run": False,
            "objects": dep_rs_pod(prefix="batch", namespace="warehouse"),
        },
    )
    check(r.status_code == 201 and r.json()["status"] == "pending", "pending ticket opened")

    r = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "crash-midpass",
            "namespace": "logistics",
            "auto_run": False,
            "objects": dep_rs_pod(prefix="crash", namespace="logistics"),
        },
    )
    check(r.status_code == 201, "second pending ticket opened (will be marked running+killed)")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="gsb-e2e-"))
    db_path = workdir / "restore.db"
    print(f"workdir: {workdir}")

    server = UvicornServer(db_path)
    try:
        server.start()
        print(f"server #1 up at {BASE_URL} (db={db_path})")
        with httpx.Client(base_url=BASE_URL, timeout=10) as client:
            docs = client.get("/docs")
            check(docs.status_code == 200 and "swagger" in docs.text.lower(), "/docs serves Swagger UI")
            phase_lost_receipt(client)
            phase_collision(client)
            phase_withdraw(client)
            phase_pending_tickets(client)

        print("\n=== Stopping server #1 (simulating container restart) ===")
        server.stop()

        # Simulate a process killed mid-pass: crash-midpass was left 'running'.
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE jobs SET status='running' WHERE job_id='crash-midpass'")
        conn.commit()
        conn.close()

        server.start()
        print(f"server #2 up at {BASE_URL} with the SAME database volume")
        with httpx.Client(base_url=BASE_URL, timeout=10) as client:
            # Old ticket still queryable, UID unchanged.
            body = client.get("/api/restore-jobs/restore-demo-0001").json()
            check(body["status"] == "completed", "old ticket still completed after restart")
            st = status_map(body)
            check(bool(st["Pod/web-7d9f6b8c5-abcde"]["target_uid"]), "new UIDs still queryable by ticket no")

            body = client.get("/api/restore-jobs/pending-after-restart").json()
            check(body["status"] == "pending", "pending ticket survived restart")
            r = client.post("/api/restore-jobs/pending-after-restart/retry")
            check(r.status_code == 200, "retry of pending ticket -> 200")
            body = wait_job(client, "pending-after-restart")
            check(body["status"] == "completed", "pending ticket continued after restart via retry")
            st = status_map(body)
            target = client.get("/api/target/objects", params={"namespace": "warehouse"}).json()
            pod = [o for o in target if o["name"] == "batch-pod"][0]
            check(
                pod["manifest"]["metadata"]["ownerReferences"][0]["uid"]
                == st["ReplicaSet/batch-rs"]["target_uid"],
                "post-restart child got confirmed owner UID",
            )

            # Startup auto-recovery of stale 'running' ticket.
            body = wait_job(client, "crash-midpass")
            check(body["status"] == "completed", "stale 'running' ticket auto-resumed on startup")

            # Withdrawal survived the restart and stays deactivated.
            rep = client.get("/api/restore-jobs/withdraw-e2e-0001/withdrawal")
            check(rep.status_code == 200 and len(rep.json()["deleted_uids"]) == 3,
                  "withdrawal report + deleted UIDs survive restart")
            r = client.post("/api/restore-jobs/withdraw-e2e-0001/retry")
            check(r.status_code == 200 and r.json()["status"] == "withdrawn",
                  "retry after restart still cannot revive withdrawn ticket")
            rows = client.get("/api/target/objects", params={"namespace": "cleanup"}).json()
            check(len(rows) == 2, "withdrawn cleanup set unchanged after restart/retry")

            jobs = client.get("/api/restore-jobs").json()
            ids = {j["job_id"] for j in jobs}
            check(
                {"restore-demo-0001", "restore-collision-0001", "pending-after-restart",
                 "crash-midpass", "withdraw-e2e-0001"} <= ids,
                "ticket list endpoint shows all tickets",
            )

        print("\n\033[32mALL E2E CHECKS PASSED\033[0m")
        print(f"database left at: {db_path}")
        return 0
    finally:
        server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
