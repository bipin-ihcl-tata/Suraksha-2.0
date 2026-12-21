import logging
from dataclasses import dataclass
from datetime import date

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import (
    actions, dates, excel_extract, executor, graph_client, narrator,
    plan_store, profiler, reconcile, report, validation_agent, vocabulary_resolver,
)
from .cache import TTLCache
from .config import get_settings
from .plan_schema import Plan
from .plan_store import PlanRejected, PlanUnavailable
from .schemas import SummaryRequest, SummaryResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

app = FastAPI(title="Project Suraksha — Compliance & License Gap Summary")

app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")


def _fmt_date_filter(value: str | None) -> str:
    """ISO date string (as stored on `summary`/item dicts for JSON consumers) ->
    "DD-Mon-YYYY" for display, via the same formatter every other surface uses --
    never a raw ISO string shown to the reader."""
    if not value:
        return "—"
    return dates.fmt_table_date(date.fromisoformat(value))


templates.env.filters["fmt_date"] = _fmt_date_filter

_parsed_cache = TTLCache(ttl_seconds=get_settings().cache_ttl_seconds)
_summary_cache = TTLCache(ttl_seconds=get_settings().cache_ttl_seconds)


@dataclass
class PublicationGate:
    """Whether a specific unit's report may be published, combining the
    file-version-wide reconciliation issues, any still-unresolved vocabulary
    values, and (when an executor result is supplied) that unit's own
    item-level identity conflicts / date contradictions. The single thing
    every hotel-facing route must consult before rendering anything."""

    reconciliation: reconcile.ReconcileResult
    vocab: vocabulary_resolver.VocabSyncResult

    def blocking_reason(self, property_string: str, executor_result: dict | None = None) -> str | None:
        reason = self.reconciliation.blocking_reason_for(property_string)
        if reason:
            return reason
        for unresolved in self.vocab.unresolved:
            if property_string in unresolved.affected_properties:
                return (
                    f"A value in this unit's '{unresolved.field}' field could not yet be classified by central "
                    f"compliance and may be hiding real work -- this report is paused until it is resolved."
                )
        if executor_result is not None:
            for key in ("A", "B", "C", "D", "E"):
                for item in executor_result[key]["items"]:
                    if item.get("reconciliation_conflicts"):
                        return (
                            "This unit has a statutory/licence occurrence with conflicting data (owner, approver, "
                            "task or due date) that must be reconciled before this report can be finalized."
                        )
                    if item.get("date_contradiction"):
                        return (
                            "This unit has an item marked overdue by its source sheet with a due date still in the "
                            "future -- this contradiction must be resolved before this report can be finalized."
                        )
        return None

    def central_warnings(self) -> list[str]:
        """Full diagnostics for compliance staff only -- may name other
        units; never attached to any single hotel's own report."""
        return [issue.message for issue in self.reconciliation.central_issues()]


async def _get_parsed_data(drive_id: str, item_id: str, last_modified: str | None, download_url: str | None) -> dict:
    cache_key = f"{drive_id}:{item_id}:{last_modified}"
    cached = _parsed_cache.get(cache_key)
    if cached is not None:
        return cached
    file_bytes = await graph_client.download_bytes(drive_id, item_id, download_url)
    data = excel_extract.extract_workbook(file_bytes)
    _parsed_cache.set(cache_key, data)
    return data


async def _get_plan_and_data(drive_id: str, item_id: str, last_modified: str | None, download_url: str | None) -> tuple[dict, Plan, PublicationGate]:
    data = await _get_parsed_data(drive_id, item_id, last_modified, download_url)
    # The fingerprint alone (sheet/header names, no row scanning) is cheap enough
    # to compute inline on every request. The full profile -- which scans every
    # column of every sheet -- is only built lazily, inside plan_store.get_or_create,
    # on the cold path where the planner LLM must actually be called; every other
    # request (the common case: a cached or default plan already matches) now
    # skips that cost entirely instead of paying for it unconditionally.
    fingerprint = profiler.compute_fingerprint(data)
    try:
        plan = await run_in_threadpool(
            plan_store.get_or_create, fingerprint, data, lambda: profiler.build_profile(data)
        )
    except PlanRejected as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "This workbook's layout needs review before it can be summarized.",
                "plan": exc.plan.model_dump(),
                "errors": exc.validation.errors,
                "warnings": exc.validation.warnings,
            },
        ) from exc
    except PlanUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if not any(rule.derivable for rule in plan.categories.values()):
        raise HTTPException(
            status_code=422,
            detail="This file does not look like a Project Suraksha compliance export (no category could be derived).",
        )

    version_key = f"{drive_id}:{item_id}:{last_modified or reconcile.content_digest(data)}"

    # A new value in a mapped status/approval_status column must reach the planner even
    # when the layout (headers) hasn't changed and a plan is already approved -- this
    # resolves/merges the current approved vocabulary into the structural plan before
    # anything downstream (reconciliation, executor) ever runs.
    vocab_result = await run_in_threadpool(vocabulary_resolver.sync_version, version_key, plan, data)
    effective_plan = vocab_result.plan

    # Even a previously-approved plan must be re-checked against *this* file version
    # before any hotel summary is published from it -- a new export can introduce a
    # per-unit cross-check mismatch the plan never saw. The vocabulary revision is
    # folded into the cache key too: the bundle is shared across every file version
    # with this layout fingerprint, so resolving a new value while processing a
    # *different* file version must invalidate a reconciliation already cached for
    # this one, not leave it silently pinned to a stale mapping.
    reconcile_cache_key = f"{version_key}:vocabrev{vocab_result.revision}"
    reconciliation = await run_in_threadpool(reconcile.reconcile_version, reconcile_cache_key, effective_plan, data)
    if reconciliation.status == "failed":
        raise HTTPException(
            status_code=422,
            detail={
                "message": "This file version failed reconciliation and cannot be summarized yet.",
                "errors": reconciliation.errors,
            },
        )

    gate = PublicationGate(reconciliation=reconciliation, vocab=vocab_result)
    return data, effective_plan, gate


async def _get_plan_and_data_for_file_id(file_id: str) -> tuple[dict, Plan, PublicationGate, dict]:
    # Fetched exactly once per request -- every downstream use (cache key, the
    # template's displayed file name, the reconciliation version key) refers to
    # this same metadata snapshot, so the file and the report can never drift
    # apart if the underlying file changes mid-request.
    meta = await graph_client.get_file_meta(file_id)
    data, plan, gate = await _get_plan_and_data(meta["drive_id"], meta["id"], meta["last_modified"], meta["download_url"])
    return data, plan, gate, meta


def _summarize(data: dict, plan: Plan, property_string: str, cache_key_prefix: str, gate: PublicationGate) -> dict:
    today = dates.today()
    try:
        result = executor.run_plan(data, plan, property_string, today)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # Narration never bypasses a blocking decision -- it only ever runs on data
    # that's already cleared the gate.
    blocking_reason = gate.blocking_reason(property_string, result)
    if blocking_reason:
        raise HTTPException(status_code=422, detail={"message": blocking_reason, "property": property_string})

    # Share only completed reports across the HTML and JSON routes. A new
    # status mapping or a changed reviewer must invalidate prior approvals.
    settings = get_settings()
    cache_key = (
        f"{cache_key_prefix}:{property_string}:{today.isoformat()}:vocab{gate.vocab.revision}:"
        f"{narrator.PROMPT_VERSION}:{validation_agent.PROMPT_VERSION}:{settings.narrative_llm}"
    )
    cached = _summary_cache.get(cache_key)
    if cached is not None:
        return cached

    summary = narrator.generate(result, property_string, today, data)
    if summary["validation"]["status"] not in ("unavailable", "narration_failed"):
        _summary_cache.set(cache_key, summary)
    return summary


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    files = await graph_client.list_compliance_files()
    return templates.TemplateResponse("index.html", {"request": request, "files": files})


@app.get("/select-property", response_class=HTMLResponse)
async def select_property(request: Request, file_id: str):
    data, plan, _gate, meta = await _get_plan_and_data_for_file_id(file_id)
    properties = executor.list_properties(data, plan)
    return templates.TemplateResponse(
        "select_property.html",
        {"request": request, "file_id": file_id, "file_name": meta["name"], "properties": properties},
    )


@app.get("/property-summary", response_class=HTMLResponse)
async def property_summary(request: Request, file_id: str, property: str):
    data, plan, gate, meta = await _get_plan_and_data_for_file_id(file_id)
    if property not in executor.list_properties(data, plan):
        raise HTTPException(status_code=404, detail=f"Property '{property}' not found in this file.")
    cache_key_prefix = f"{meta['drive_id']}:{meta['id']}:{meta['last_modified']}"
    # _summarize may call the narrator LLM (real network latency) -- keep it off the event loop.
    summary = await run_in_threadpool(_summarize, data, plan, property, cache_key_prefix, gate)
    return templates.TemplateResponse(
        "property_summary.html", {"request": request, "file_id": file_id, "summary": summary}
    )


def _highest_risk(categories: list[dict]) -> str:
    if any(c["risk"] == "High" for c in categories):
        return "High"
    if any(c["risk"] == "Medium" for c in categories):
        return "Medium"
    return "–"


def _oldest_approval_wait(approval_ageing: dict) -> int | None:
    known = [v["oldest_days"] for v in approval_ageing.values() if v.get("oldest_days") is not None]
    return max(known) if known else None


def _dashboard_sort_key(row: dict) -> tuple:
    """Overdue units first, then expired count, overdue count, unique open
    count; hotel code breaks ties."""
    return (
        0 if row["unique_overdue"] > 0 else 1,
        -row["expired_count"],
        -row["unique_overdue"],
        -row["unique_open"],
        row["hotel_code"] or "",
    )


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, file_id: str):
    data, plan, gate, meta = await _get_plan_and_data_for_file_id(file_id)
    today = dates.today()

    # One pass over each sheet, shared across every property, instead of
    # re-scanning the whole workbook per hotel.
    try:
        batch_result = await run_in_threadpool(executor.run_plan_for_all_properties, data, plan, today)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    rows = []
    crashed = []
    for prop, result in batch_result.items():
        try:
            summary = report.assemble(prop, today, result, data, render_markdown=False)
        except Exception as exc:  # a genuinely malformed row for this unit must not take down the whole dashboard
            crashed.append({"property": prop, "reason": str(exc)})
            continue

        categories = summary["categories"]
        expired_count = sum(
            1 for c in categories if c["key"] == "E" for item in c["items"] if item.get("status") == "Expired"
        )
        pending_approvals = next((c["count"] for c in categories if c["key"] == "D"), 0)
        blocked_reason = gate.blocking_reason(prop, result)
        rows.append(
            {
                "property": prop,
                "hotel_name": summary["hotel_name"],
                "hotel_code": summary["hotel_code"],
                "categories": [
                    {k: c[k] for k in ("name", "count", "risk", "derivable", "assumed_zero")}
                    for c in categories
                ],
                "highest_risk": _highest_risk(categories),
                "unique_open": summary["unique_item_count"],
                "unique_overdue": actions.unique_overdue_count(categories),
                "expired_count": expired_count,
                "pending_approvals": pending_approvals,
                "oldest_approval_wait": _oldest_approval_wait(summary["approval_ageing"]),
                "blocked_reason": blocked_reason,
            }
        )

    rows.sort(key=_dashboard_sort_key)
    category_names = [c["name"] for c in rows[0]["categories"]] if rows else []

    # Blocked (gated) and crashed units are excluded from the portfolio's "reliable"
    # totals but stay fully visible to central staff, with the report link disabled.
    reliable_rows = [r for r in rows if not r["blocked_reason"]]
    blocked_rows = [r for r in rows if r["blocked_reason"]]

    portfolio = {
        "property_count": len(rows),
        "reliable_count": len(reliable_rows),
        "blocked_count": len(blocked_rows),
        "crashed_count": len(crashed),
        "unique_open_total": sum(r["unique_open"] for r in reliable_rows),
        "unique_overdue_total": sum(r["unique_overdue"] for r in reliable_rows),
        "expired_total": sum(r["expired_count"] for r in reliable_rows),
        "pending_approvals_total": sum(r["pending_approvals"] for r in reliable_rows),
        "needs_review_count": len(blocked_rows),
        "central_warnings": gate.central_warnings(),
        "calculation_date": today.isoformat(),
    }

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "file_id": file_id,
            "file_name": meta["name"],
            "rows": rows,
            "category_names": category_names,
            "portfolio": portfolio,
            "crashed": crashed,
        },
    )


@app.get("/api/files")
async def api_files():
    files = await graph_client.list_compliance_files()
    # never expose the pre-authenticated SharePoint download_url over a public API
    return [{k: v for k, v in f.items() if k != "download_url"} for f in files]


@app.get("/api/properties")
async def api_properties(file_id: str = Query(...)):
    data, plan, _gate, _meta = await _get_plan_and_data_for_file_id(file_id)
    return {"properties": executor.list_properties(data, plan)}


@app.post("/api/summary", response_model=SummaryResponse)
async def api_summary(req: SummaryRequest):
    try:
        item = await graph_client.resolve_share_url(req.file_url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not resolve file_url via SharePoint: {exc}") from exc

    drive_id = item["parentReference"]["driveId"]
    item_id = item["id"]
    last_modified = item.get("lastModifiedDateTime")
    download_url = item.get("@microsoft.graph.downloadUrl")

    data, plan, gate = await _get_plan_and_data(drive_id, item_id, last_modified, download_url)

    matches = executor.resolve_property(data, plan, req.property_code)
    if len(matches) == 0:
        raise HTTPException(status_code=404, detail=f"No property matched code '{req.property_code}'.")
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail={"message": "Multiple properties matched this code.", "matches": matches},
        )

    cache_key_prefix = f"{drive_id}:{item_id}:{last_modified}"
    # _summarize may call the narrator LLM (real network latency) -- keep it off the event loop,
    # same as the HTML property-summary route.
    return await run_in_threadpool(_summarize, data, plan, matches[0], cache_key_prefix, gate)


@app.post("/api/plan/approve")
async def approve_plan(fingerprint: str, admin_api_key: str = Query(...)):
    settings = get_settings()
    if not settings.admin_api_key or admin_api_key != settings.admin_api_key:
        raise HTTPException(status_code=403, detail="Invalid admin API key.")
    try:
        stored = plan_store.approve(fingerprint)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"fingerprint": fingerprint, "approved": stored.approved, "source": stored.source}
