---
name: suraksha-compliance-summary
description: Generate a per-hotel/property compliance and license gap summary from the Project Suraksha compliance Excel export (ComplianceStatus-*.xls), showing an "At a Glance" risk table plus a Consolidated Action List. Use when the user asks for a Project Suraksha status, compliance summary, or license gap summary for a specific hotel/property, or wants to compare compliance risk across properties.
---

# Project Suraksha — Compliance & License Gap Summary

Produces, for a single hotel/property, an action-point compliance/license breakdown — delivered as chat text (or an HTML/PDF report if asked), never as an `.eml`/email draft. See this folder's `CLAUDE.md` ("Project Suraksha — Hotel Compliance & License Gap Summary") for the full sheet-by-sheet workbook reference and the "Mandatory first step whenever a new source file shows up" protocol; read it before writing any code if it's not already fresh in context.

This skill describes the manual, chat-driven procedure for a human asking you to analyze a workbook directly. The running FastAPI app in this folder does the equivalent work deterministically without an LLM call per request — see `CLAUDE.md`'s "This file vs. the running app" section and the project root `README.md`.

## Step 0 — Is this a workbook you've already profiled?

If the source file's sheet names/structure haven't been reviewed before (new filename, or `CLAUDE.md`'s Workbook Structure Report doesn't match what you see when you open it), **stop and produce a Workbook Structure Report first** per `CLAUDE.md`'s protocol — 2 lines per sheet (what it holds, what it's for), including hidden sheets — before computing anything. Do not reuse a prior file's category-to-sheet mapping by default against a workbook you haven't actually looked at.

## Step 1 — Locate the source file and read it

Find `ComplianceStatus-*.xls` in this folder (glob for it — the filename includes whoever exported it, e.g. `ComplianceStatus-monica.sharma.xls`, and may change). It's a legacy `.xls` file: `openpyxl` cannot open it. Use `xlrd` (`pip install xlrd` if missing) via `xlrd.open_workbook(path)`.

## Step 2 — Resolve the exact property string

Don't guess the `Property` column's exact text. Search `Due Compliances` or `License` for the hotel code the user gave you (e.g. `1002`, `1019`) as a substring, and use whatever full string comes back (format is `"<City> - <Hotel Name>-<HotelCode>"`). If zero or multiple distinct strings match, tell the user and ask which one, rather than picking.

## Step 3 — Work out which sheets answer what's being asked

Don't assume any fixed category list for a workbook you haven't profiled. For `ComplianceStatus-monica.sharma.xls` specifically, the 5-category mapping is now **confirmed** (empirically verified, not just hypothesized) — see `CLAUDE.md`'s "Confirmed category-to-sheet mapping" section — and encoded directly in `default_plan.json`, applied by `executor.py`, which also already handles: deduping `Due`/`Overdue Compliances` by `Instance Id`; resolving the exact `Property` string from a hotel code; and reading `License` only (its `Status` + `Approval Status` columns cover all three license categories — `Pending License - Owner/Approver` are proven redundant and not read separately). For a manual/chat analysis of this exact file, re-derive the same counts by hand following that mapping. For a *different* workbook, treat that mapping as a hypothesis to re-verify, not a given — the app would also regenerate its `Plan` via `planner.py` in that case.

Assign a Risk Level per category if producing an "At a Glance"-style table: **High** for anything overdue/expired or a materially large count, **Medium** for due-later-but-not-urgent items, and `–` only when the count is genuinely 0.

## Step 4 — Output format (chat only, never an email draft)

Follow `CLAUDE.md`'s "Output conventions (confirmed report format)" section exactly — header, At a Glance table (all 5 categories, even zeros), one-line urgency banner, detail sections for non-zero categories only (expired/overdue listed individually; due-but-not-overdue items grouped by owner+deadline when there are many), then the Consolidated Action List (`# | Action | Responsible | Deadline | Priority`) grouped the same way with Critical/High/Medium priority bands.

Default delivery is chat text (markdown tables); only produce an HTML/PDF file if asked. The `.eml` files in this folder are reference samples of an earlier email template's wording only — read them for phrasing/structure if needed, but never generate or send one as the deliverable.

## When asked to run this across multiple/all properties

Confirm scope before fanning out (all properties vs. a named subset) — this file can have hundreds of distinct properties, and generating all of them unprompted is expensive and likely not what's wanted on a first pass.
