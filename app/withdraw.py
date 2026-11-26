"""Ticket withdrawal (recall) with owner-reference aware cleanup.

Correctness model
-----------------
* **Provenance is authoritative.** Whether a simulated target object belongs
  to a ticket is decided from ``target_objects.provenance_job`` (stamped at
  create time), not from the ticket's per-object status. Objects whose create
  receipt was lost are therefore still found and deleted: the target row was
  committed before the simulated receipt error was raised.
* **Dependencies come from live UIDs.** Dependency edges are read from the
  ``metadata.ownerReferences[].uid`` of the objects *currently existing in the
  ticket namespace*. A UID that does not resolve to an existing same-namespace
  target object is not a dependency.
* **Keep external objects + their owner closure.** Every object whose
  provenance is not this ticket is preserved. Walking its owner chain upward,
  every ticket-born object reached is retained as an "owner still in use";
  every other ticket-born object is deleted. Retention never propagates
  downward to dependants of a retained owner.
* **Analyse freely, commit on fresh references.** Preview analysis takes only
  short store read locks and never the ticket lock, so restores in other
  namespaces keep running. The real commit re-analyses references while
  holding the store lock and one SQLite transaction; the commit-time result
  is the final delete/keep decision.
* **Busy ticket -> 409.** Withdrawal uses the same per-ticket non-blocking
  lock as the restore engine and also rejects a persisted ``running`` state.
* **Deactivate atomically.** Target deletes, ticket object-state rewrites, the
  ticket status change and the withdrawal report commit together; a failure
  rolls all of it back.
"""
from __future__ import annotations

import logging
from collections import deque
from typing import Any

from .config import (
    JOB_RUNNING,
    JOB_WITHDRAWN,
    ST_WD_DELETED,
    ST_WD_DISCARDED,
    ST_WD_RETAINED,
)
from .db import Store
from .kube import object_key
from .restore import _job_lock

logger = logging.getLogger("withdraw")


class WithdrawBusy(Exception):
    """409: the ticket is currently restoring."""


class WithdrawCommitError(Exception):
    """500: the atomic withdrawal commit failed and was rolled back."""


# --------------------------------------------------------------------------- #
# Analysis (pure over a same-namespace target snapshot)
# --------------------------------------------------------------------------- #


def _owner_ref_uids(node: dict[str, Any]) -> list[str]:
    manifest = node.get("manifest")
    if isinstance(manifest, str):
        import json

        try:
            manifest = json.loads(manifest)
        except ValueError:
            manifest = {}
    meta = (manifest or {}).get("metadata") or {}
    refs = meta.get("ownerReferences") or []
    uids: list[str] = []
    if isinstance(refs, list):
        for ref in refs:
            if isinstance(ref, dict) and ref.get("uid"):
                uids.append(str(ref["uid"]))
    return uids


def _ref(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "uid": node["uid"],
        "kind": node["kind"],
        "namespace": node["namespace"],
        "name": node["name"],
        "object_key": object_key(node["kind"], node["name"]),
        "provenance_job": node.get("provenance_job"),
        "provenance_key": node.get("provenance_key"),
    }


def analyze_namespace(store: Store, namespace: str, job_id: str) -> dict[str, Any]:
    """Build the withdrawal plan from current same-namespace target rows.

    Reads through a single locked query and then walks an in-memory snapshot,
    so the graph analysis itself does not block other store work.
    """
    rows = store.target_list(namespace)
    nodes: list[dict[str, Any]] = []
    for row in rows:
        node = dict(row)
        if isinstance(node.get("manifest"), str):
            import json

            try:
                node["manifest"] = json.loads(node["manifest"])
            except ValueError:
                node["manifest"] = {}
        nodes.append(node)

    by_uid: dict[str, dict[str, Any]] = {n["uid"]: n for n in nodes if n.get("uid")}
    candidates = [n for n in nodes if n.get("provenance_job") == job_id]
    external = [n for n in nodes if n.get("provenance_job") != job_id]
    candidate_uids = {n["uid"] for n in candidates}

    # For every out-of-ticket root, BFS upward through resolvable owner UIDs
    # and record one shortest path to every reachable ticket-born owner.
    # retained_uid -> list of (blocker node, path-of-keys root..owner)
    witnesses: dict[str, list[tuple[dict[str, Any], list[str]]]] = {}
    blocker_blocks: dict[str, set[str]] = {}

    for root in external:
        prev: dict[str, str | None] = {root["uid"]: None}
        queue: deque[str] = deque([root["uid"]])
        while queue:
            uid = queue.popleft()
            node = by_uid.get(uid)
            if node is None:
                continue
            for owner_uid in _owner_ref_uids(node):
                if owner_uid not in by_uid or owner_uid in prev:
                    # Missing UID / other namespace (not in index) is ignored;
                    # 'in prev' is the cycle guard.
                    continue
                prev[owner_uid] = uid
                queue.append(owner_uid)

        reachable_candidates = [u for u in prev if u in candidate_uids]
        if not reachable_candidates:
            continue

        blocks: set[str] = set()
        for cand_uid in reachable_candidates:
            path_uids = [cand_uid]
            cur = cand_uid
            while prev.get(cur) is not None:
                cur = prev[cur]  # type: ignore[assignment]
                path_uids.append(cur)
            path_uids.reverse()  # external root first, retained owner last
            path_keys = [
                object_key(by_uid[u]["kind"], by_uid[u]["name"]) for u in path_uids
            ]
            witnesses.setdefault(cand_uid, []).append((root, path_keys))
            blocks.add(cand_uid)
        blocker_blocks[root["uid"]] = blocks

    retained_uids = set(witnesses.keys())
    retained = [
        {
            "node": by_uid[uid],
            "witnesses": witnesses[uid],
        }
        for uid in retained_uids
    ]
    retained.sort(key=lambda item: object_key(item["node"]["kind"], item["node"]["name"]))

    blockers = []
    for uid, blocks in blocker_blocks.items():
        blockers.append({"node": by_uid[uid], "block_uids": blocks})
    blockers.sort(key=lambda item: object_key(item["node"]["kind"], item["node"]["name"]))

    deletable = [n for n in candidates if n["uid"] not in retained_uids]
    deletable.sort(key=lambda n: object_key(n["kind"], n["name"]))
    candidates_sorted = sorted(
        candidates, key=lambda n: object_key(n["kind"], n["name"])
    )
    external_sorted = sorted(external, key=lambda n: object_key(n["kind"], n["name"]))

    return {
        "namespace": namespace,
        "job_id": job_id,
        "by_uid": by_uid,
        "candidates": candidates_sorted,
        "external": external_sorted,
        "deletable": deletable,
        "retained": retained,
        "blockers": blockers,
    }


# --------------------------------------------------------------------------- #
# Report shaping
# --------------------------------------------------------------------------- #


def build_report(
    plan: dict[str, Any],
    *,
    committed: bool,
    job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    deleted_nodes = plan["deletable"]
    retained_entries = plan["retained"]
    blocker_entries = plan["blockers"]

    deleted_uids = [n["uid"] for n in deleted_nodes]
    retained_owner_uids = [entry["node"]["uid"] for entry in retained_entries]
    blocking_uids = [entry["node"]["uid"] for entry in blocker_entries]

    retained_owners: list[dict[str, Any]] = []
    for entry in retained_entries:
        node = entry["node"]
        blocked_by = [_ref(b) for b, _path in entry["witnesses"]]
        paths = [path for _b, path in entry["witnesses"]]
        retained_owners.append(
            {
                **_ref(node),
                "blocked_by": blocked_by,
                "blocked_by_uids": [b["uid"] for b, _p in entry["witnesses"]],
                "reference_paths": paths,
            }
        )

    blocking_objects: list[dict[str, Any]] = []
    for entry in blocker_entries:
        node = entry["node"]
        block_nodes = [plan["by_uid"][u] for u in sorted(entry["block_uids"])]
        blocking_objects.append(
            {
                **_ref(node),
                "blocks": [object_key(n["kind"], n["name"]) for n in block_nodes],
                "blocks_uids": [n["uid"] for n in block_nodes],
            }
        )

    external_refs = [_ref(n) for n in plan["external"]]
    status = JOB_WITHDRAWN if committed else ((job or {}).get("status"))

    report: dict[str, Any] = {
        "committed": committed,
        "job_id": plan["job_id"],
        "namespace": plan["namespace"],
        "status": status,
        "withdrawn": committed,
        "deactivated": committed,
        "withdrawn_at": None,
        "message": None,
        "summary": {
            "ticket_born_objects": len(plan["candidates"]),
            "deleted": len(deleted_nodes),
            "retained_owners": len(retained_entries),
            "blocking_objects": len(blocker_entries),
            "external_objects_in_namespace": len(plan["external"]),
        },
        # Primary query triple.
        "deleted_uids": deleted_uids,
        "retained_owners": retained_owners,
        "blocking_objects": blocking_objects,
        # Convenience / compatibility aliases (multiple naming conventions).
        "deleted": list(deleted_uids),
        "removed_uids": list(deleted_uids),
        "deleted_objects": [_ref(n) for n in deleted_nodes],
        "retained_owner_uids": retained_owner_uids,
        "retained_uids": list(retained_owner_uids),
        "kept_owners": [dict(o) for o in retained_owners],
        "kept_owner_uids": list(retained_owner_uids),
        "preserved_owners": [dict(o) for o in retained_owners],
        "blockers": [dict(b) for b in blocking_objects],
        "external_dependants": [dict(b) for b in blocking_objects],
        "dependent_objects": [dict(b) for b in blocking_objects],
        "blocking_object_uids": blocking_uids,
        "blocker_uids": list(blocking_uids),
        "preserved_external_objects": external_refs,
        "external_objects_preserved": list(external_refs),
    }
    if not committed:
        report["planned_deletion_uids"] = list(deleted_uids)
        report["restore_in_progress"] = (
            _job_lock(plan["job_id"]).locked()
            or (job or {}).get("status") == JOB_RUNNING
        )
    return report


def _object_updates(
    store: Store, plan: dict[str, Any]
) -> tuple[list[dict[str, Any]], int]:
    """Rewrite ticket object rows to terminal withdrawal audit states."""
    job_id = plan["job_id"]
    retained_uid_to_blockers = {
        entry["node"]["uid"]: [b for b, _p in entry["witnesses"]]
        for entry in plan["retained"]
    }
    deleted_uids = {n["uid"] for n in plan["deletable"]}
    candidate_by_identity = {
        (n["kind"], n["namespace"], n["name"]): n for n in plan["candidates"]
    }

    updates: list[dict[str, Any]] = []
    discarded = 0
    for rec in store.list_objects(job_id):
        node = candidate_by_identity.get((rec.kind, rec.namespace, rec.name))
        if node is None:
            discarded += 1
            updates.append(
                {
                    "object_key": rec.object_key,
                    "status": ST_WD_DISCARDED,
                    "target_uid": None,  # COALESCE keeps any prior UID
                    "message": (
                        "ticket withdrawn: no live target object born from this "
                        "ticket existed at commit time; nothing to delete"
                    ),
                }
            )
            continue

        if node["uid"] in deleted_uids:
            updates.append(
                {
                    "object_key": rec.object_key,
                    "status": ST_WD_DELETED,
                    "target_uid": node["uid"],
                    "message": (
                        "ticket withdrawn: target object deleted by provenance "
                        f"match; target UID {node['uid']}"
                    ),
                }
            )
        else:
            blockers = retained_uid_to_blockers.get(node["uid"], [])
            who = ", ".join(object_key(b["kind"], b["name"]) for b in blockers[:5])
            more = "" if len(blockers) <= 5 else f" (+{len(blockers) - 5} more)"
            updates.append(
                {
                    "object_key": rec.object_key,
                    "status": ST_WD_RETAINED,
                    "target_uid": node["uid"],
                    "message": (
                        "ticket withdrawn but owner retained: still referenced by "
                        f"{len(blockers)} out-of-ticket object(s): {who}{more}"
                    ),
                }
            )
    return updates, discarded


# --------------------------------------------------------------------------- #
# Public operations
# --------------------------------------------------------------------------- #


def preview_withdrawal(store: Store, job_id: str) -> dict[str, Any] | None:
    """Non-mutating reference analysis. Returns None for an unknown ticket."""
    job = store.get_job(job_id)
    if job is None:
        return None
    plan = analyze_namespace(store, job["namespace"], job_id)
    return build_report(plan, committed=False, job=job)


def execute_withdrawal(store: Store, job_id: str) -> dict[str, Any] | None:
    """Commit a withdrawal.

    Returns the stored report, or ``None`` when the ticket does not exist.
    Raises :class:`WithdrawBusy` for a running ticket (HTTP 409) and
    :class:`WithdrawCommitError` when the atomic commit failed and was rolled
    back (HTTP 500, prior state preserved).
    """
    job = store.get_job(job_id)
    if job is None:
        return None

    existing = store.get_withdrawal(job_id)
    if job["status"] == JOB_WITHDRAWN and existing is not None:
        report = dict(existing["report"])
        report["idempotent"] = True
        return report

    # A persisted 'running' state means a reconciliation pass is in flight
    # (the restore engine holds the same ticket lock while it has that state).
    if job["status"] == JOB_RUNNING:
        raise WithdrawBusy(
            f"ticket {job_id} has a restore pass in progress (status=running); "
            "withdraw once the pass settles"
        )

    lock = _job_lock(job_id)
    if not lock.acquire(blocking=False):
        raise WithdrawBusy(
            f"ticket {job_id} is currently being restored; withdrawal conflicts "
            "with the running pass"
        )

    try:
        # The store RLock makes re-analysis + the transaction one critical
        # section w.r.t. every other store writer. Other namespaces are only
        # blocked for this short commit, never during preview analysis.
        with store._lock:
            fresh = store.get_job(job_id)
            if fresh is None:
                return None
            if fresh["status"] == JOB_WITHDRAWN:
                wd = store.get_withdrawal(job_id)
                if wd is not None:
                    report = dict(wd["report"])
                    report["idempotent"] = True
                    return report
            if fresh["status"] == JOB_RUNNING:
                raise WithdrawBusy(
                    f"ticket {job_id} entered the running state; retry withdrawal shortly"
                )

            plan = analyze_namespace(store, fresh["namespace"], job_id)
            object_updates, discarded = _object_updates(store, plan)
            report = build_report(plan, committed=True, job=fresh)
            report["summary"]["ticket_records_without_target_object"] = discarded

            n_del = len(report["deleted_uids"])
            n_keep = len(report["retained_owners"])
            n_block = len(report["blocking_objects"])
            job_message = (
                f"withdrawn by operator: {n_del} ticket-born object(s) deleted, "
                f"{n_keep} owner(s) retained for {n_block} out-of-ticket "
                "dependant(s); ticket deactivated"
            )
            report["message"] = job_message

            try:
                saved = store.apply_withdrawal(
                    job_id,
                    namespace=fresh["namespace"],
                    deleted_uids=report["deleted_uids"],
                    object_updates=object_updates,
                    report=report,
                    job_message=job_message,
                    withdrawn_status=JOB_WITHDRAWN,
                )
            except Exception as exc:
                logger.exception("withdrawal commit for ticket %s failed", job_id)
                raise WithdrawCommitError(
                    f"withdrawal commit failed and was rolled back: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            saved["idempotent"] = False
            return saved
    finally:
        try:
            lock.release()
        except RuntimeError:
            pass
