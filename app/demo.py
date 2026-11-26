"""One-click seeded scenario for the /docs withdrawal demonstration.

The operator normally discovers UIDs from ``GET /api/restore-jobs/{id}`` and
plants/creates the out-of-ticket dependants through the target API. This helper
sets the whole scene up in one call: a chain plus a lost-receipt object is
restored, then three out-of-ticket objects with ownerReferences pointing at
the confirmed new UIDs are planted.
"""
from __future__ import annotations

from typing import Any

from .db import Store
from .kube import new_uid
from .service import open_job
from .target import SimulatedTarget
from .withdraw import preview_withdrawal


def seed_withdrawal_demo(store: Store, target: SimulatedTarget) -> dict[str, Any]:
    suffix = new_uid().replace("-", "")[:12]
    job_id = f"withdraw-demo-{suffix}"
    namespace = f"wd-{suffix}"

    objects: list[dict[str, Any]] = [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "base-config",
                "namespace": namespace,
                "uid": f"src-base-{suffix}",
            },
            "data": {"LOG_LEVEL": "info"},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "app",
                "namespace": namespace,
                "uid": f"src-dep-{suffix}",
            },
            "spec": {
                "replicas": 2,
                "selector": {"matchLabels": {"app": "wd-demo"}},
                "template": {
                    "metadata": {"labels": {"app": "wd-demo"}},
                    "spec": {
                        "containers": [
                            {"name": "app", "image": "nginx:1.27"}
                        ]
                    },
                },
            },
        },
        {
            "apiVersion": "apps/v1",
            "kind": "ReplicaSet",
            "metadata": {
                "name": "app-rs",
                "namespace": namespace,
                "uid": f"src-rs-{suffix}",
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "name": "app",
                        "uid": f"src-dep-{suffix}",
                        "controller": True,
                    }
                ],
            },
            "spec": {"replicas": 2},
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": "app-pod",
                "namespace": namespace,
                "uid": f"src-pod-{suffix}",
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "ReplicaSet",
                        "name": "app-rs",
                        "uid": f"src-rs-{suffix}",
                        "controller": True,
                    }
                ],
            },
            "spec": {"containers": [{"name": "app", "image": "nginx:1.27"}]},
        },
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": "db-credentials",
                "namespace": namespace,
                "uid": f"src-secret-{suffix}",
            },
            "type": "Opaque",
            "stringData": {"password": "wrong-backup-secret"},
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "lost-config",
                "namespace": namespace,
                "uid": f"src-lost-{suffix}",
            },
            "data": {"note": "create commits but receipt is lost once"},
        },
    ]
    faults = [{"object_key": "ConfigMap/lost-config", "lose_receipt_times": 1}]

    view, _created = open_job(
        store,
        target,
        job_id=job_id,
        namespace=namespace,
        objects=objects,
        faults=faults,
        auto_run=True,
    )

    records = {r.object_key: r for r in store.list_objects(job_id)}
    dep_uid = records["Deployment/app"].target_uid
    secret_uid = records["Secret/db-credentials"].target_uid
    if not dep_uid or not secret_uid:
        raise RuntimeError("demo setup failed: owner UIDs were not confirmed")

    ext_base_uid = f"wd-ext-base-{suffix}"
    ext_top_uid = f"wd-ext-top-{suffix}"
    extra_direct_uid = f"wd-extra-direct-{suffix}"

    external_objects = [
        {
            # Direct out-of-ticket dependant of the Deployment: Deployment is
            # retained, but retention does not cascade down to RS/Pod.
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "extra-direct",
                "namespace": namespace,
                "uid": extra_direct_uid,
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "name": "app",
                        "uid": dep_uid,
                    }
                ],
            },
            "data": {"why": "external object directly owned by restored Deployment"},
        },
        {
            # External intermediate owned by the restored Secret.
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "ext-base",
                "namespace": namespace,
                "uid": ext_base_uid,
                "ownerReferences": [
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "name": "db-credentials",
                        "uid": secret_uid,
                    }
                ],
            },
        },
        {
            # Its child: dependency reaches the Secret through an external
            # owner chain, so the Secret is retained too.
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "ext-top",
                "namespace": namespace,
                "uid": ext_top_uid,
                "ownerReferences": [
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "name": "ext-base",
                        "uid": ext_base_uid,
                    }
                ],
            },
        },
    ]
    planted = [target.plant_foreign(obj) for obj in external_objects]

    plan = preview_withdrawal(store, job_id)
    return {
        "job_id": job_id,
        "namespace": namespace,
        "job_status": view["status"],
        "setup": (
            "Restored 6 ticket objects (ConfigMap/lost-config has a lost "
            "receipt but exists in the target) and planted 3 out-of-ticket "
            "ConfigMaps with ownerReferences to confirmed new UIDs."
        ),
        "try_next": {
            "withdraw": f"POST /api/restore-jobs/{job_id}/withdraw",
            "query_report": f"GET /api/restore-jobs/{job_id}/withdrawal",
            "preview": f"GET /api/restore-jobs/{job_id}/withdrawal/preview",
            "target_objects": f"GET /api/target/objects?namespace={namespace}",
        },
        "planted_external_objects": [
            {
                "object_key": f"{o['kind']}/{o['name']}",
                "uid": o["uid"],
                "provenance_job": o.get("provenance_job"),
            }
            for o in planted
        ],
        "preview": plan,
        "job": view,
    }
