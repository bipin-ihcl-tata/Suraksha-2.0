import logging

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import excel_extract, graph_client, llm_agent
from .cache import TTLCache
from .config import get_settings
from .schemas import SummaryRequest, SummaryResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

app = FastAPI(title="Project Suraksha — Compliance & License Gap Summary")

app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

_parsed_cache = TTLCache(ttl_seconds=get_settings().cache_ttl_seconds)


async def _get_parsed_data(drive_id: str, item_id: str, last_modified: str | None, download_url: str | None) -> dict:
    cache_key = f"{drive_id}:{item_id}:{last_modified}"
    cached = _parsed_cache.get(cache_key)
    if cached is not None:
        return cached
    file_bytes = await graph_client.download_bytes(drive_id, item_id, download_url)
    data = excel_extract.extract_workbook(file_bytes)
    _parsed_cache.set(cache_key, data)
    return data


async def _get_parsed_data_for_file_id(file_id: str) -> dict:
    meta = await graph_client.get_file_meta(file_id)
    return await _get_parsed_data(meta["drive_id"], meta["id"], meta["last_modified"], meta["download_url"])


def _summarize_property(data: dict, property_string: str, cache_key_prefix: str) -> dict:
    filtered = excel_extract.filter_to_property(data, property_string)
    cache_key = f"{cache_key_prefix}:{property_string}"
    return llm_agent.generate_summary(filtered, property_string, cache_key)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    files = await graph_client.list_compliance_files()
    return templates.TemplateResponse("index.html", {"request": request, "files": files})


@app.get("/select-property", response_class=HTMLResponse)
async def select_property(request: Request, file_id: str):
    meta = await graph_client.get_file_meta(file_id)
    data = await _get_parsed_data_for_file_id(file_id)
    properties = excel_extract.list_properties(data)
    return templates.TemplateResponse(
        "select_property.html",
        {"request": request, "file_id": file_id, "file_name": meta["name"], "properties": properties},
    )


@app.get("/property-summary", response_class=HTMLResponse)
async def property_summary(request: Request, file_id: str, property: str):
    meta = await graph_client.get_file_meta(file_id)
    data = await _get_parsed_data_for_file_id(file_id)
    if property not in excel_extract.list_properties(data):
        raise HTTPException(status_code=404, detail=f"Property '{property}' not found in this file.")
    cache_key_prefix = f"{meta['drive_id']}:{meta['id']}:{meta['last_modified']}"
    summary = _summarize_property(data, property, cache_key_prefix)
    return templates.TemplateResponse(
        "property_summary.html", {"request": request, "file_id": file_id, "summary": summary}
    )


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, file_id: str):
    meta = await graph_client.get_file_meta(file_id)
    data = await _get_parsed_data_for_file_id(file_id)
    cache_key_prefix = f"{meta['drive_id']}:{meta['id']}:{meta['last_modified']}"

    rows = []
    for prop in excel_extract.list_properties(data):
        summary = _summarize_property(data, prop, cache_key_prefix)
        high_count = sum(1 for c in summary["categories"] if c["risk"] == "High")
        total_gaps = sum(c["count"] for c in summary["categories"])
        rows.append(
            {
                "property": prop,
                "categories": [{"name": c["name"], "count": c["count"], "risk": c["risk"]} for c in summary["categories"]],
                "high_risk_categories": high_count,
                "total_gaps": total_gaps,
            }
        )
    rows.sort(key=lambda r: (-r["high_risk_categories"], -r["total_gaps"]))
    category_names = [c["name"] for c in rows[0]["categories"]] if rows else []

    return templates.TemplateResponse(
        "dashboard.html",
        {"request": request, "file_id": file_id, "file_name": meta["name"], "rows": rows, "category_names": category_names},
    )


@app.get("/api/files")
async def api_files():
    files = await graph_client.list_compliance_files()
    # never expose the pre-authenticated SharePoint download_url over a public API
    return [{k: v for k, v in f.items() if k != "download_url"} for f in files]


@app.get("/api/properties")
async def api_properties(file_id: str = Query(...)):
    data = await _get_parsed_data_for_file_id(file_id)
    return {"properties": excel_extract.list_properties(data)}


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

    data = await _get_parsed_data(drive_id, item_id, last_modified, download_url)

    matches = excel_extract.resolve_property(data, req.property_code)
    if len(matches) == 0:
        raise HTTPException(status_code=404, detail=f"No property matched code '{req.property_code}'.")
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail={"message": "Multiple properties matched this code.", "matches": matches},
        )

    cache_key_prefix = f"{drive_id}:{item_id}:{last_modified}"
    return _summarize_property(data, matches[0], cache_key_prefix)
