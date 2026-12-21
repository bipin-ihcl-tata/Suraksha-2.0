# Project Suraksha — Hotel Compliance & License Gap Summary

Scoped to this folder. Produces a per-hotel/property compliance and license gap summary from a compliance Excel export. See the `suraksha-compliance-summary` skill (`.claude/skills/suraksha-compliance-summary/SKILL.md` in this folder) for the step-by-step procedure — this file is the reference data/gotchas behind it.

**When to trigger:** User asks for a per-property/hotel compliance or license status summary, references "Project Suraksha", or wants action points from a compliance Excel export — e.g. "give me the compliance summary for <hotel>", "what's the compliance status for property X".

## This file vs. the running app

This folder is also a FastAPI backend (see the project root `README.md` for the architecture). The deployed app does **not** send this file, `SKILL.md`, or raw workbook rows to an LLM on every request — that would be slow, costly and non-deterministic. Instead:

- `profiler.py` turns a workbook into a compact profile (sheet/column names, a few sample rows, distinct status values) — never full row data.
- `planner.py` calls an LLM **once per new workbook layout** (cached by a layout fingerprint in `plan_store.py`) to produce a `Plan` — a sheet/column/value mapping, not a report.
- `executor.py` applies the plan in Python. The known workbook layout uses `default_plan.json` and needs no planning call.
- The API matches the full property code, including alphanumeric codes like `COIHCL`. Actions and overdue callouts count each occurrence once, even when an expired licence also needs approval. Category tables retain both entries.
- New action mappings must match the source sheet role, field and actual category filter for every affected row. An unresolved mapping pauses reports for affected properties.
- When `NARRATIVE_LLM=true`, `validation_agent.py` reviews only edits submitted by `narrator.py`. The narrator gets up to two correction rounds for rejected edits. Earlier approvals stand, omitted fields stay omitted and unapproved wording falls back to the source or a short workbook reference. Keep AI diagnostics in API metadata and logs. Hotel HTML and Markdown show the final content and genuine source warnings. The dashboard skips the narrative steps.
- The report's "as of" date is **always today** (`dates.today()`, `Asia/Kolkata`), never read from the workbook.

The content below — the Workbook Structure Report, the confirmed category-to-sheet mapping, the output conventions — remains the source of truth: it's what a human doing ad hoc chat-based analysis should follow directly, and it's exactly what `default_plan.json`/`planner.py` encode for the app to apply mechanically. If you change the mapping here, update `default_plan.json` to match (or let the planner regenerate it against the new layout).

## Mandatory first step whenever a new source file shows up

Before doing any categorization, counting, or summary generation against a compliance workbook you haven't profiled before (new filename, different sheet names/structure, or simply not yet reviewed in this project) — **always produce a Workbook Structure Report first**, the same way it was done for `ComplianceStatus-monica.sharma.xls` below. Do not assume a new file matches that file's sheet names, column layout, or category logic; exports can and do change.

To produce the report:
1. Open the workbook (`xlrd` for legacy `.xls`, `openpyxl` for `.xlsx`) and list every sheet, including hidden ones (`xlrd`: a sheet's entry in `wb._sheet_visibility` — `0` visible, `1`/`2` hidden; `openpyxl`: `ws.sheet_state`). Don't skip hidden sheets.
2. For each sheet, note its row/column count, read its header row(s) (header rows aren't always row 0 — scan down until you find the real column labels), and sample a handful of data rows to see what's actually populated.
3. Write exactly 2 lines per sheet, business-friendly, no column-by-column explanation unless necessary to understand the sheet:
   - Line 1: what information/records the sheet holds.
   - Line 2 ("Purpose:"): what the sheet is for / what it represents in the overall workbook.
4. Only after that report exists — and ideally after the user has confirmed it still matches their expectations — re-derive which sheets map to whatever categories/output the user actually wants. Don't carry over a prior file's category-to-sheet mapping by default; re-check it against the new structure.

## Workbook Structure Report — `ComplianceStatus-monica.sharma.xls`

Legacy `.xls` format — `openpyxl` cannot open it ("does not support the old .xls file format"); use `xlrd` (`pip install xlrd`) instead. 14 sheets total, 1 hidden (`Data`).

I. **Compliance Status** – The workbook's cover/dashboard sheet, showing a single summary snapshot (Complied, Complied with Exception, Not Applicable, Overdue, Due) for the whole portfolio over the reporting period.
Purpose: Gives leadership a one-glance health check of overall compliance before drilling into any detail sheet.

II. **Data** *(hidden sheet)* – Holds the same status totals and brand-wise percentage breakdown that feed the chart on the Compliance Status sheet.
Purpose: Backing data for the dashboard visuals — not meant to be read directly, which is why it's hidden.

III. **Locationwise Summary** – Brand-level counts (Taj, SeleQtions, Vivanta, Gateway, Ginger) of delayed/not-updated items and non-compliances, bucketed by how many days overdue, alongside complied/exception/not-applicable totals.
Purpose: A brand-wide rollup to compare compliance health across brands rather than individual hotels.

IV. **LocationWise Details** – The same delayed/non-compliance/complied figures as the summary sheet, but broken down to each individual property and department.
Purpose: The drill-down view used to identify exactly which hotels are driving the brand-level numbers.

V. **Non Compliances** – A register meant to record confirmed compliance violations along with penalty cost, corrective action plan, and plan status/due date; in this export it holds headers only, with no live records.
Purpose: Tracks acknowledged non-compliances under remediation — currently empty, meaning none are formally logged as of this export.

VI. **Due Compliances** – A full row-level list of every statutory compliance task due within the reporting period that has not yet been updated on the tool, across all properties.
Purpose: The master pending-task list owners need to act on before their respective deadlines.

VII. **Overdue Compliances** – The same row-level detail as Due Compliances, but limited to tasks whose due date has already passed without being updated.
Purpose: Flags the most urgent compliance gaps that have already missed their legal deadline.

VIII. **Overdue -Approver** – Aggregated counts, by approver and property, of delayed/not-updated compliance items and non-compliances needing corrective action, split by days overdue.
Purpose: Identifies which approvers are sitting on the largest backlog of compliance items.

IX. **Overdue -Owner** – The same aggregated overdue breakdown as the Approver sheet, but grouped by the task Owner instead.
Purpose: Identifies which owners have the heaviest workload of compliance updates still pending.

X. **License** – The master row-level list of every statutory license tracked across the portfolio, including its current status (Valid, Renewal Due, Work In Progress, Expired, Not Obtained) and approval status.
Purpose: The single source of truth for license health at every property, regardless of whether any action is currently pending.

XI. **Pending License - Owner** – A filtered subset of the License sheet showing only licenses the responsible Owner has not yet updated on the tool.
Purpose: Flags where the first step of the licensing workflow — the owner's data entry — is still outstanding.

XII. **Pending License - Approver** – A filtered subset of the License sheet showing only licenses the Owner has updated but the Approver has not yet reviewed.
Purpose: Flags where licenses are stuck waiting on approver sign-off rather than owner action.

XIII. **Location Details** – A reference list mapping every Brand/Ownership/Entity/Region/State/City/Property/Department combination used across the workbook.
Purpose: The lookup table defining the full location hierarchy the tool tracks — not a reporting sheet itself.

XIV. **Legislation Details** – A reference list of every legislation (Act/Rule) the tool monitors, paired with the state and department it applies to.
Purpose: The lookup table of applicable laws underlying every compliance task in the other sheets — not a reporting sheet itself.

## Confirmed category-to-sheet mapping (verified, encoded in `default_plan.json`, applied by `executor.py`)

Re-derived from scratch after the full 14-sheet review above (not assumed from an earlier pass). Verified empirically — not just by column name — before being relied on:

- **A. Statutory Compliance – Not Updated on Tool** → union of `Due Compliances` + `Overdue Compliances` rows for the property, deduped by `Instance Id`. Confirmed these two sheets are **not** subsets of each other, so both must be read and unioned, not just one.
- **B. Statutory Compliance – Pending Approver Review** → confirmed **not derivable** from this export: `Due Compliances`/`Overdue Compliances` have only one status field (`Current Status`), and across every row in the entire workbook it is always `"Not Updated"` — never any other value; `Approval Required` is `"Yes"` for every row too, so it can't serve as a proxy either; and no compliance-side equivalent of `Pending License - Approver` exists among the 14 sheets. `default_plan.json` marks category B `derivable: false` rather than hardcoding a 0 count — `executor.py` then reports it as unavailable (the app's `assumed_zero` handling, not a flat 0), and a future export that does supply approval data would make it derivable again without a code change.
- **C. Licenses – Renewal Due / Work In Progress** → `License` sheet rows for the property with `Status` in {Renewal Due, Work In Progress}.
- **D. Licenses – Pending Approver Action on Tool** → `License` sheet rows for the property with `Approval Status = "Pending for Approval"`.
- **E. Licenses Expired / Not Obtained / Not Updated** → `License` sheet rows for the property with `Status` in {Expired, Not Obtained, Not Updated}.

**Key discovery:** `License` alone answers C, D, and E — it carries two independent status columns (`Status` = physical/tool-entry state, `Approval Status` = owner/approver workflow state), unlike compliances which only have one. `Pending License - Owner` and `Pending License - Approver` were verified **set-equal by Instance Id** to `License` filtered by `Status = "Not Updated"` and `Approval Status = "Pending for Approval"` respectively — fully redundant, so the script reads `License` only and doesn't touch those two sheets.

**Open item — `Approval Status = "SentBack"`** (approver rejected it, sent back to the owner): currently **excluded** from category E by decision — including it would double-count a license already in category C whenever `Status` is also `"Work In Progress"` (confirmed to occur in practice, not just theoretical). Revisit this exclusion if/when a precedence rule is agreed.

Gotchas that still apply (re-verify for any new file):
- `Property` column values are formatted `"<City> - <Hotel Name>-<HotelCode>"`, e.g. `"Mumbai - Taj Mahal Palace & Tower-1002"`. Don't guess the exact string — search for the hotel code substring first and use what's actually there.
- Date cells are Excel serials — convert with `xlrd.xldate_as_datetime(value, wb.datemode)`.

## Output conventions (confirmed report format)

- **Reference `.eml` samples** in this folder are base64/MIME-encoded email drafts showing an earlier template's wording and structure (At a Glance table, lettered sections, Consolidated Action List) — useful for phrasing/structure ideas, but the actual deliverable to the user is **chat text (or an HTML/PDF report if asked), not an email** — never generate or send an `.eml`/email draft for this.
- Default delivery is **chat text** (markdown tables) unless the user asks for an HTML/PDF file — don't generate a file unprompted.

**Report structure, in this order:**

1. **Header** — property name + hotel code as a markdown H2, e.g. `## At a Glance — <Property Name> (<code>)`.
2. **At a Glance table** — `Category | Count | Risk Level`, all 5 categories in fixed order (A–E), even the zero ones (so the reader can see what's *not* a problem, not just what is). Bold the risk word when it's High/Medium; use a plain `–` for zero.
3. **One-line banner** — total action-item count across all categories, plus a callout of the single most urgent fact (e.g. "X are already overdue" or "X licenses have already expired"). If nothing is overdue/expired, say so explicitly (e.g. "None of the N compliance tasks are overdue yet") rather than omitting the sentence — the absence of urgency is itself useful information.
4. **Detail section per non-zero category only** — skip zero categories entirely here (they already showed as 0 in the At a Glance table):
   - **Expired/overdue items**: list every row individually in a small table (these are few and each matters on its own) — Area, License/Task, Legislation (if relevant), Expired/Overdue date, Owner → Approver.
   - **Due (not-yet-overdue) items, when there are many**: don't list one row per task — group into a table by `Due Date | Area | Items (grouped description + count) | Owner → Approver`, e.g. combine same owner + same due date into one row like "4 GST filing compliances" rather than four separate rows.
   - **License renewal-due / pending-approval items**: usually few enough to list individually (Area, License, Legislation, Due Date, Owner → Approver).
5. **Consolidated Action List** — `# | Action | Responsible | Deadline | Priority`, one row per owner+deadline group (same grouping as step 4's due-items table, plus the overdue/expired items each as their own row). Priority bands: **Critical** = already overdue or expired; **High** = due soon (roughly within the next ~2 weeks of the report date); **Medium** = due later in the period.

Group rows sharing the same owner + deadline into one action line rather than listing every single task separately when there are many — this is the single biggest lever for keeping a 20+ item hotel readable instead of a wall of near-duplicate rows.
