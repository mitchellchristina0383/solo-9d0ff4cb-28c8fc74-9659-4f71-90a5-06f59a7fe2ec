"""FastAPI entrypoint for the Kubernetes backup restore service.

Run locally / in Compose:
    uvicorn app.main:app --host 0.0.0.0 --port 8000

Open http://localhost:8000/docs to submit backups and query ticket status.
"""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from . import __version__
from .config import default_db_path
from .db import Store
from .demo import seed_withdrawal_demo
from .restore import JobValidationError, try_run_job
from .schemas import (
    FOREIGN_OBJECT_EXAMPLE,
    JOB_CREATE_OPENAPI_EXTRA,
    JobOut,
    JobSummaryOut,
    RestoreJobCreate,
    TargetObjectOut,
    WithdrawalReportOut,
)
from .service import job_summaries, job_view, open_job
from .target import SimulatedTarget, TargetConflict
from .withdraw import (
    WithdrawBusy,
    WithdrawCommitError,
    execute_withdrawal,
    preview_withdrawal,
)

logger = logging.getLogger("restore")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def create_app(db_path: str | None = None, *, resume_stale: bool = True) -> FastAPI:
    db_path = db_path or default_db_path()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = Store(db_path)
        target = SimulatedTarget(store)
        app.state.store = store
        app.state.target = target

        # A process killed mid-pass leaves jobs in 'running'. Continue them
        # in background threads after restart; every step is reconciled.
        if resume_stale:
            for job_id in store.stale_running_jobs():
                logger.info("resuming interrupted ticket %s after startup", job_id)
                t = threading.Thread(
                    target=try_run_job, args=(store, target, job_id), daemon=True
                )
                t.start()
        try:
            yield
        finally:
            store.close()

    app = FastAPI(
        title="Kubernetes Backup Restore Service",
        version=__version__,
        description=(
            "Restores controllers and their sub-resources into a new cluster. "
            "Owners are restored first; ownerReference UIDs are rewritten to "
            "the UIDs confirmed in the target. Tickets are idempotent and "
            "survive restarts.\n\n"
            "**Withdraw a wrong-backup ticket:** call "
            "`POST /api/demo/withdrawal-scenario` for a one-click scene, copy "
            "the returned `job_id`, then call "
            "`POST /api/restore-jobs/{job_id}/withdraw` and "
            "`GET /api/restore-jobs/{job_id}/withdrawal`.\n\n"
            "**Quick restore demo in /docs:** open `POST /api/restore-jobs`, "
            "use the prefilled `restore-demo-0001` example (one lost receipt), "
            "call it once, then call "
            "`POST /api/restore-jobs/restore-demo-0001/retry`."
        ),
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---------------- meta ----------------

    @app.get("/", tags=["meta"])
    def root() -> dict[str, str]:
        return {
            "service": "k8s-backup-restore",
            "version": __version__,
            "docs": "/docs",
            "health": "/healthz",
        }

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        store: Store = app.state.store
        with store._lock:  # cheap connectivity check
            store._conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "db": store.path}

    # ---------------- restore jobs ----------------

    @app.post(
        "/api/restore-jobs",
        response_model=JobOut,
        tags=["restore-jobs"],
        summary="Open (or idempotently replay) a restore ticket",
        openapi_extra=JOB_CREATE_OPENAPI_EXTRA,
    )
    def create_restore_job(payload: RestoreJobCreate, response: Response) -> dict[str, Any]:
        store: Store = app.state.store
        target: SimulatedTarget = app.state.target
        try:
            view, created = open_job(
                store,
                target,
                job_id=payload.job_id,
                namespace=payload.namespace,
                objects=payload.objects,
                faults=[f.model_dump(exclude_none=True) for f in payload.faults],
                auto_run=payload.auto_run,
            )
        except JobValidationError as exc:
            raise HTTPException(status_code=400, detail={"message": "invalid backup package", "issues": exc.issues})
        except ValueError as exc:
            raise HTTPException(status_code=409, detail={"message": str(exc)})
        response.status_code = 201 if created else 200
        return view

    @app.get(
        "/api/restore-jobs",
        response_model=list[JobSummaryOut],
        tags=["restore-jobs"],
        summary="List restore tickets",
    )
    def list_restore_jobs() -> list[dict[str, Any]]:
        return job_summaries(app.state.store)

    @app.get(
        "/api/restore-jobs/{job_id}",
        response_model=JobOut,
        tags=["restore-jobs"],
        summary="Query per-object status and new target UIDs by ticket number",
    )
    def get_restore_job(job_id: str) -> dict[str, Any]:
        view = job_view(app.state.store, job_id)
        if view is None:
            raise HTTPException(status_code=404, detail={"message": f"unknown ticket {job_id}"})
        return view

    @app.post(
        "/api/restore-jobs/{job_id}/retry",
        response_model=JobOut,
        tags=["restore-jobs"],
        summary="Retry / continue the original ticket (idempotent reconciliation)",
    )
    def retry_restore_job(job_id: str) -> dict[str, Any]:
        store: Store = app.state.store
        target: SimulatedTarget = app.state.target
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"message": f"unknown ticket {job_id}"})
        if job["status"] == "withdrawn":
            # Deactivated: answer with the unchanged ticket, never run it.
            return job_view(store, job_id)  # type: ignore[return-value]
        ran = try_run_job(store, target, job_id)
        if not ran:
            raise HTTPException(status_code=409, detail={"message": f"ticket {job_id} is already being processed"})
        view = job_view(store, job_id)
        # Lost a race with a concurrent withdrawal: the pass refused to run.
        if view is not None and view["status"] == "withdrawn":
            return view
        return view  # type: ignore[return-value]

    # ---------------- withdrawal / recall ----------------

    def _withdraw_or_404(job_id: str) -> dict[str, Any]:
        store: Store = app.state.store
        if store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail={"message": f"unknown ticket {job_id}"})
        try:
            report = execute_withdrawal(store, job_id)
        except WithdrawBusy as exc:
            raise HTTPException(status_code=409, detail={"message": str(exc), "job_id": job_id})
        except WithdrawCommitError as exc:
            raise HTTPException(status_code=500, detail={"message": str(exc)})
        if report is None:
            raise HTTPException(status_code=404, detail={"message": f"unknown ticket {job_id}"})
        view = job_view(store, job_id)
        assert view is not None
        view["idempotent"] = bool(report.get("idempotent"))
        return view

    @app.post(
        "/api/restore-jobs/{job_id}/withdraw",
        response_model=JobOut,
        tags=["withdrawal"],
        summary=(
            "Withdraw (recall) a wrong-backup ticket: delete its created "
            "objects except owners still referenced by out-of-ticket objects"
        ),
    )
    @app.post(
        "/api/restore-jobs/{job_id}/recall",
        response_model=JobOut,
        tags=["withdrawal"],
        include_in_schema=False,
        summary="Alias of POST /api/restore-jobs/{job_id}/withdraw",
    )
    @app.post(
        "/api/restore-jobs/{job_id}/revoke",
        response_model=JobOut,
        tags=["withdrawal"],
        include_in_schema=False,
        summary="Alias of POST /api/restore-jobs/{job_id}/withdraw",
    )
    @app.post(
        "/api/restore-jobs/{job_id}/cancel",
        response_model=JobOut,
        tags=["withdrawal"],
        include_in_schema=False,
        summary="Alias of POST /api/restore-jobs/{job_id}/withdraw",
    )
    @app.delete(
        "/api/restore-jobs/{job_id}",
        response_model=JobOut,
        tags=["withdrawal"],
        include_in_schema=False,
        summary="DELETE alias: withdraw (recall) the ticket and clean its objects",
    )
    def withdraw_restore_job(job_id: str) -> dict[str, Any]:
        return _withdraw_or_404(job_id)

    @app.post(
        "/api/restore-jobs/{job_id}/withdrawal",
        response_model=JobOut,
        tags=["withdrawal"],
        include_in_schema=False,
        summary="Alias of POST /api/restore-jobs/{job_id}/withdraw",
    )
    def withdraw_restore_job_alias(job_id: str) -> dict[str, Any]:
        return _withdraw_or_404(job_id)

    @app.post(
        "/api/withdrawals/{job_id}",
        response_model=JobOut,
        tags=["withdrawal"],
        include_in_schema=False,
        summary="Compatibility alias for ticket withdrawal",
    )
    def withdraw_by_toplevel_alias(job_id: str) -> dict[str, Any]:
        return _withdraw_or_404(job_id)

    def _withdrawal_report_or_404(job_id: str) -> dict[str, Any]:
        store: Store = app.state.store
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"message": f"unknown ticket {job_id}"})
        row = store.get_withdrawal(job_id)
        if row is None:
            preview = preview_withdrawal(store, job_id)
            raise HTTPException(
                status_code=404,
                detail={
                    "message": (
                        f"ticket {job_id} has not been withdrawn yet; "
                        "live reference analysis included as 'preview'"
                    ),
                    "job_id": job_id,
                    "preview": preview,
                },
            )
        return row["report"]

    @app.get(
        "/api/restore-jobs/{job_id}/withdrawal",
        response_model=WithdrawalReportOut,
        tags=["withdrawal"],
        summary="Query deleted UIDs, retained owners and blocking objects by ticket number",
    )
    def get_withdrawal(job_id: str) -> dict[str, Any]:
        return _withdrawal_report_or_404(job_id)

    @app.get(
        "/api/restore-jobs/{job_id}/withdraw",
        response_model=WithdrawalReportOut,
        tags=["withdrawal"],
        summary="Alias of GET /api/restore-jobs/{job_id}/withdrawal",
    )
    def get_withdrawal_alias(job_id: str) -> dict[str, Any]:
        return _withdrawal_report_or_404(job_id)

    @app.get(
        "/api/withdrawals/{job_id}",
        response_model=WithdrawalReportOut,
        tags=["withdrawal"],
        include_in_schema=False,
        summary="Compatibility alias for the withdrawal report",
    )
    def get_withdrawal_toplevel_alias(job_id: str) -> dict[str, Any]:
        return _withdrawal_report_or_404(job_id)

    @app.get(
        "/api/restore-jobs/{job_id}/withdrawal/preview",
        response_model=WithdrawalReportOut,
        tags=["withdrawal"],
        summary="Dry-run owner-reference analysis without deleting or deactivating",
    )
    def preview_withdrawal_route(job_id: str) -> dict[str, Any]:
        report = preview_withdrawal(app.state.store, job_id)
        if report is None:
            raise HTTPException(status_code=404, detail={"message": f"unknown ticket {job_id}"})
        return report

    # ---------------- one-click /docs demo setup ----------------

    @app.post(
        "/api/demo/withdrawal-scenario",
        status_code=201,
        tags=["demo"],
        summary="One-click setup for the /docs withdrawal demonstration",
    )
    def seed_withdrawal_scenario() -> dict[str, Any]:
        return seed_withdrawal_demo(app.state.store, app.state.target)

    # ---------------- lenient single endpoint for raw K8s JSON ----------------

    @app.post(
        "/api/restore",
        response_model=JobOut,
        tags=["restore-jobs"],
        summary="Lenient submit: bare object, array, K8s List or envelope",
        include_in_schema=True,
    )
    async def restore_lenient(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail={"message": "request body must be JSON"})

        kwargs: dict[str, Any] = {"faults": [], "auto_run": True, "job_id": None, "namespace": None}
        if isinstance(body, list):
            kwargs["objects"] = body
        elif isinstance(body, dict):
            if isinstance(body.get("objects"), list):
                kwargs["objects"] = body["objects"]
                kwargs["job_id"] = body.get("job_id")
                kwargs["namespace"] = body.get("namespace")
                kwargs["faults"] = body.get("faults") or []
                kwargs["auto_run"] = body.get("auto_run", True)
            elif body.get("kind") == "List" and isinstance(body.get("items"), list):
                kwargs["objects"] = body["items"]
            elif isinstance(body.get("items"), list):
                kwargs["objects"] = body["items"]
            elif body.get("kind") and isinstance(body.get("metadata"), dict):
                kwargs["objects"] = [body]
            else:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "message": (
                            "unrecognized body: send a K8s object, an array of "
                            "objects, a v1 List, or an envelope with 'objects'"
                        )
                    },
                )
        else:
            raise HTTPException(status_code=400, detail={"message": "body must be object or array"})

        store: Store = app.state.store
        target: SimulatedTarget = app.state.target
        try:
            view, _ = open_job(store, target, **kwargs)
        except JobValidationError as exc:
            raise HTTPException(status_code=400, detail={"message": "invalid backup package", "issues": exc.issues})
        except ValueError as exc:
            raise HTTPException(status_code=409, detail={"message": str(exc)})
        return view

    # ---------------- simulated target inspection / seeding ----------------

    @app.get(
        "/api/target/objects",
        response_model=list[TargetObjectOut],
        tags=["simulated-target"],
        summary="List objects currently stored in the simulated new cluster",
    )
    def list_target_objects(namespace: str | None = Query(default=None)) -> list[dict[str, Any]]:
        return app.state.target.list(namespace)

    @app.post(
        "/api/target/objects",
        response_model=TargetObjectOut,
        status_code=201,
        tags=["simulated-target"],
        summary="Plant a foreign object in the target (for collision tests)",
        openapi_extra={
            "requestBody": {
                "content": {"application/json": {"examples": {"foreign": {"value": FOREIGN_OBJECT_EXAMPLE}}}}
            }
        },
    )
    def plant_target_object(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload.get("kind"), str) or not isinstance(payload.get("metadata"), dict):
            raise HTTPException(status_code=400, detail={"message": "object requires 'kind' and 'metadata'"})
        if not payload["metadata"].get("name"):
            raise HTTPException(status_code=400, detail={"message": "object requires 'metadata.name'"})
        target: SimulatedTarget = app.state.target
        try:
            planted = target.plant_foreign(payload)
        except TargetConflict as exc:
            raise HTTPException(status_code=409, detail={"message": str(exc)})
        return planted

    return app


# uvicorn app.main:app
app = create_app()
