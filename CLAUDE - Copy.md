# Project Suraksha — Hotel Compliance & License Gap Summary

Scoped to this folder. Produces a per-hotel/property compliance and license gap summary from the compliance Excel export. See the `suraksha-compliance-summary` skill (`.claude/skills/suraksha-compliance-summary/SKILL.md` in this folder) for the step-by-step procedure — this file is the reference data/gotchas behind it.

**When to trigger:** User asks for a per-property/hotel compliance or license status summary, references "Project Suraksha", or wants action points from the compliance Excel export — e.g. "give me the compliance summary for <hotel>", "what's the compliance status for property X".

**Source file:** `ComplianceStatus-monica.sharma.xls` (in this folder) — legacy `.xls` format. `openpyxl` cannot open it ("does not support the old .xls file format") — use `xlrd` (`pip install xlrd`) instead.

**Key sheets** (loaded via `xlrd.open_workbook(path).sheet_by_name(name)`):
- `Due Compliances` (header row index 2, data from row 3) — compliances due within the report period. `Current Status` (col 28) is always `'Not Updated'` in this export — there is no "Pending Approval" status captured for compliances here.
- `Overdue Compliances` (same column layout) — compliances already past due date and still not updated. Its rows are **not always a subset** of `Due Compliances` — union both sheets by `Instance Id` (col 3) to avoid double-counting when computing a total.
- `License` (header row index 3, data from row 4) — master list of every license, regardless of status. `Status` (col 34): Valid / Renewal Due / Work In Progress / Expired / Not Obtained. `Approval Status` (col 36): Approved / Pending.
- `Pending License - Owner` / `Pending License - Approver` — pre-filtered subsets of `License` for "owner hasn't updated yet" and "owner updated, approver hasn't reviewed" respectively (these two sheets have no `Approval Status` column).
- `Property` column values are formatted `"<City> - <Hotel Name>-<HotelCode>"`, e.g. `"Mumbai - Taj Mahal Palace & Tower-1002"`. Don't guess the exact string — search for the hotel code substring first (it appears in `Due Compliances`/`Overdue Compliances`/`License` alike) and use what's actually there.
- Date cells are Excel serials — convert with `xlrd.xldate_as_datetime(value, wb.datemode)`.

**The five action-point categories** (map 1:1 to the "At a Glance" table the user wants):
1. **Statutory Compliance – Not Updated on Tool** → union of `Due Compliances` + `Overdue Compliances` rows for the property, de-duplicated by Instance Id.
2. **Statutory Compliance – Pending Approver Action** → not derivable from this export (compliances only carry a "Not Updated" status here; there's no owner/approver split for them like there is for licenses). Per user instruction, report this as **0**, don't just flag it as unavailable — but don't assume it's truly zero in reality, just that this file doesn't track it.
3. **Licenses – Renewal Due / Work In Progress** → `License` sheet rows for the property with `Status` in {Renewal Due, Work In Progress}.
4. **Licenses – Pending Approver Action on Tool** → `Pending License - Approver` sheet rows for the property.
5. **Licenses Expired / Not Obtained / Not Updated** → `License` sheet rows with `Status` in {Expired, Not Obtained} plus `Pending License - Owner` rows for the property.

**Reference `.eml` samples** in this folder are base64/MIME-encoded email drafts showing the original template's wording and structure (At a Glance table, lettered sections, Consolidated Action List) — useful for category wording, but the actual deliverable to the user is **chat text, not an email** — never generate or send an `.eml`/email draft for this.

**Output format:** "At a Glance" table (Category | Count | Risk Level) first, then item-level detail tables per non-zero category, then a "Consolidated Action List" (# | Action | Responsible | Deadline | Priority) — group rows sharing the same owner + deadline into one action line rather than listing every single compliance task separately when there are many (e.g. "Update 9 food safety/hygiene compliances (Housekeeping)" instead of 9 separate rows).
