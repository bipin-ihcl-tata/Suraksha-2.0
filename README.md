# Project Suraksha

Project Suraksha turns a SharePoint Excel export into a **hotel action list** and a **portfolio dashboard**. Hotel teams can see what is overdue, who needs to act and which approvals are pending. The Command Centre compares properties and flags reports that need reconciliation.

The FastAPI service serves HTML pages and returns structured JSON with a Markdown report. A downstream workflow such as Copilot Studio can use that response to prepare an Outlook draft. The service itself does not generate PDFs, create drafts or send email.

## Architecture

Hotel reporting workflow with narration enabled

```text
Excel
  ↓
Extraction and Profiling
  ↓
Planner / Vocabulary Resolution
  ↓
Python Classification and Reconciliation
  ↓
Narrator LLM
  ↓
Validation Agent
  ↓
Correct and recheck rejected edits only (up to 2 rounds)
  ↓
Final Validated JSON
  ↓
Copilot Studio → Outlook Draft  (planned integration)
```

The reviewer checks only submitted edits. Each correction round sends the outstanding rejections to the narrator in one batch, with the original wording, last rejected draft and specific feedback. The reviewer checks only the revised text against the original facts. Approved edits stay in place. After two correction attempts, any unresolved fields use safe defaults.

The Command Centre uses the Python results and skips narration and review. See [review outcomes](#decide-when-a-report-needs-review) and [backend modules](#how-the-backend-works).

## Run locally

Use the project root, the folder containing `requirements.txt` and `app/`. The commands below use PowerShell and Python 3.12. Skip the first command if you already have a virtual environment.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

Fill in the required settings in `.env`. Keep credentials, workbooks and generated plans out of version control.

| Connection | Required variables |
| --- | --- |
| Microsoft Entra application with Graph read access to the target SharePoint site | `TENANT_ID`, `CLIENT_ID`, `CLIENT_SECRET` |
| SharePoint site, library and folder | `SITE_HOSTNAME`, `SITE_PATH`, `TARGET_LIBRARY`, `TARGET_FOLDER` |
| Azure OpenAI deployment with tool calling | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_API_VERSION`, `AZURE_OPENAI_DEPLOYMENT_NAME` |

Azure OpenAI settings are required at startup even with narration disabled. The planner can still run for unfamiliar layouts or status values.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

1. Open [Suraksha](http://127.0.0.1:8000/) and select a workbook. The picker lists `.xls` and `.xlsx` files whose names start with `ComplianceStatus`, newest first.
2. Choose a full property name from the suggestions and select **View summary**, or open the risk dashboard for all properties.
3. Open [API documentation](http://127.0.0.1:8000/docs) to inspect the request and response schemas.

## Read a hotel report

The report shows **At a Glance**, category details and a **Consolidated Action List**. The workbook's source date and the calculation date are separate. Overdue days and deadlines use the current date in `TIMEZONE`.

| Category | What needs attention | Responsible |
| --- | --- | --- |
| A | Statutory compliance still needs a tool update | Owner |
| B | Statutory compliance awaits approval | Approver |
| C | Licence renewal is due or in progress | Owner |
| D | Licence update awaits approval in the tool | Approver |
| E | Licence is expired, missing or needs a tool update | Owner |

**Use the unique totals.** A licence can appear in multiple categories. For example, an expired licence awaiting approval appears in D and E, with one consolidated action covering renewal and approval. Both responsible parties are retained. The action list and overdue callouts count the occurrence once. Separate reporting periods for a recurring task remain distinct.

**Statutory approvals (category B).** When the workbook lacks statutory approval data, the report assumes no pending approvals and shows **0 / Clear**. The API marks this case with `assumed_zero: true` and `derivable: false`. When the workbook supplies approval data, the report uses the actual count and risk. Other unavailable categories still display “Not available”.

| Measure | Rule |
| --- | --- |
| Category risk | High for any overdue item or at least 10 items. Medium for other nonempty categories. |
| Action priority | Critical if overdue, High if due within 14 days, Medium otherwise. Any overdue evidence in a combined action takes precedence. |
| Approval ageing | Days since the last owner update for B and D, where available. This is informational and does not affect risk or priority. |

## Request a summary from a workflow

Use `POST /api/summary` with a SharePoint **sharing URL** and the **full property code** as a string. Replace the example URL with a link accessible to the configured application.

```powershell
$body = @{
    file_url = 'https://contoso.sharepoint.com/:x:/s/Compliance/EXAMPLE-SHARING-LINK'
    property_code = '1002'
} | ConvertTo-Json

$report = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/summary' -ContentType 'application/json' -Body $body
$report | Select-Object hotel_code, hotel_name, unique_item_count, overdue_count, needs_review
$report.validation
```

Codes are matched exactly after trimming whitespace and ignoring case. `COIHCL` is valid for the corporate office. `141` cannot select `1141`. Keep leading zeros in the string.

### Choose what to display

- Use `hotel_code`, `hotel_name`, `source_report_date` and `calculation_date` to identify the report.
- Use `glance_callouts` for the overdue, due today and upcoming groups. The API also provides `unique_item_count` and `overdue_count` for calculations. The `banner` and `banner_original` fields have been removed.
- Use `categories`, `category_notes` and `approval_ageing` for details. Display `penalty_type` in the penalty column. A retained `penalty_type_original` can contain the full source paragraph.
- Use `action_list` for responsibilities, deadlines and priorities. `deadline` is a display label and `deadline_date` is an ISO date or null.
- Use `markdown_report` for a formatted report. HTML, Markdown and JSON share the final reviewed wording. For an HTML email, build the body from the structured fields in the downstream workflow.

### Decide when a report needs review

A successful HTTP response can still carry a review flag. Check `needs_review`, `warnings` and `validation` before sharing a report. If `needs_review` is true, route it to a person for review.

**The validation agent checks only edits submitted by the narrator.** It does not look for missing summaries. A `passed` result applies to the reviewed edits and says nothing about whether every field was rewritten.

| `validation.status` | What the report contains |
| --- | --- |
| `not_required` | No edits needed review. This includes disabled narration, no open items or no eligible changes. |
| `passed` | All reviewed edits were accepted initially or after correction. |
| `rejected` | Approved edits were applied. Withheld edits are listed in `validation.rejected_fields` with a reason and the relevant action, category or callout where applicable. |
| `unavailable` | The reviewer failed or returned an invalid or incomplete verdict. Earlier approvals stand. Unverified wording is withheld. |
| `narration_failed` | The narrator failed. The report uses source-based wording. |

The last three statuses set `needs_review` to true. The API reports distinct edits reviewed in `validation.reviewed_fields`, correction rounds in `validation.correction_attempts` (0–2) and accepted fixes in `validation.corrected_fields`. AI review diagnostics stay in API metadata and logs. Hotel HTML and Markdown retain source and compliance warnings. With narration enabled, displayed penalties are limited to 100 characters. If a long penalty has no approved short version, the report directs the reader to the workbook.

## How the backend works

| Stage | Implementation | Behavior |
| --- | --- | --- |
| Read | [Graph client](app/graph_client.py), [Excel reader](app/excel_extract.py), [workbook metadata](app/workbook_meta.py) | Download the workbook and read sheets, headers, rows and source dates. |
| Map the layout | [Profiler](app/profiler.py), [plan store](app/plan_store.py), [planner](app/planner.py), [plan validator](app/plan_validator.py) | Reuse an approved plan or the [bundled plan](app/default_plan.json) when the layout matches. Otherwise, Azure OpenAI proposes a mapping from metadata and filtered distributions. Python checks the mapping against the workbook. |
| Resolve values | [Vocabulary resolver](app/vocabulary_resolver.py), [vocabulary store](app/vocabulary_store.py) | Scan mapped status columns even on a familiar layout. Batch unfamiliar values for classification. Check action mappings against the source role, field and affected rows. |
| Calculate and reconcile | [Executor](app/executor.py), [reconciliation](app/reconcile.py), [risk](app/risk.py), [actions](app/actions.py) | Python computes the categories, occurrence identities, dates, risks, priorities and responsible parties. Unresolved values or conflicting records can block an affected hotel. |
| Write and review | [Narrator](app/narrator.py), [validation agent](app/validation_agent.py) | With narration enabled, the narrator proposes display text for one hotel. A separate Azure OpenAI call approves or rejects individual edits. The dashboard skips both calls. |
| Present | [Report builder](app/report.py), [routes](app/main.py), [API schemas](app/schemas.py), [templates](app/templates/) | Render the report from the final display fields. The dashboard excludes blocked and failed properties from its reliable totals. |

For example, if `Awaiting Clearance` appears in a licence's `Status` column, a proposed mapping to category D cannot pass because D reads `Approval Status`. If the evidence supports `Work In Progress`, category C can apply. An unresolved value pauses the affected hotel's report.

## Routes and troubleshooting

| Route | Input and purpose |
| --- | --- |
| `GET /` | Select an export from the configured SharePoint folder. |
| `GET /select-property` | Supply `file_id` to choose a property. |
| `GET /dashboard` | Supply `file_id` for the portfolio Command Centre. |
| `GET /property-summary` | Supply `file_id` and the full `property` string for the HTML report. |
| `GET /api/files` | List file metadata and IDs. |
| `GET /api/properties` | Supply `file_id` to list the workbook's full property strings. |
| `POST /api/summary` | Supply `file_url` and `property_code` in a JSON body. |
| `POST /api/plan/approve` | Administrative approval of a stored layout plan. Requires `fingerprint` and `admin_api_key` query parameters. Separate vocabulary and reconciliation checks still apply. |

For `POST /api/summary`, inspect the response's `detail` field when a request fails.

| HTTP status | What to check |
| --- | --- |
| 400 | Confirm the SharePoint link and the application's access to it. |
| 404 | Check the full property code against the selected workbook. |
| 409 | Multiple properties share the code. Review the returned matches. |
| 422 | Check the request body, workbook layout, unresolved statuses and reconciliation errors. |
| 503 | A usable layout plan was unavailable and the planner could not produce one. |

## Configuration and caching

These defaults come from [config.py](app/config.py) when a setting is absent. Restart the server after changing `.env`.

| Setting | Default | Purpose |
| --- | --- | --- |
| `NARRATIVE_LLM` | `false` | Set to `true` to enable hotel-specific narration and review together. |
| `TIMEZONE` | `Asia/Kolkata` | Set the local calculation date. |
| `CACHE_TTL_SECONDS` | `300` | Lifetime of in-process workbook and report cache entries. The SharePoint file list has a separate 60-second cache. |
| `PLAN_STORE_DIR` | `./plans` | Writable directory for layout plans and versioned vocabulary. Use persistent storage to retain decisions across deployments. |
| `PLAN_CONFIDENCE_MIN` | `0.85` | Minimum confidence for automatic acceptance of a new layout plan that passes validation. |
| `PROFILE_SAMPLE_ROWS` / `PROFILE_DISTINCT_MAX` | `5` / `30` | Local sample size and distinct-value limit for layout profiling. The separate status scan checks all rows. |
| `MASK_NAMES_IN_PROFILE` | `false` | Mask owner and approver names in local profile samples. The layout planner payload omits sample rows. |
| `ADMIN_API_KEY` | Empty | Enables the plan approval endpoint when configured. |
| `GRAPH` | `https://graph.microsoft.com/v1.0` | Microsoft Graph base URL. |

HTML and API requests share cached summaries. The cache key includes the file version, property, calculation date, vocabulary revision, narrative setting and prompt versions. Narration failures and unavailable reviews are retried on the next request.
