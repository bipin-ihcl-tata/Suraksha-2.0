from typing import Literal

from pydantic import BaseModel


class SummaryRequest(BaseModel):
    file_url: str
    property_code: str


class CategoryOut(BaseModel):
    name: str
    count: int
    risk: str
    items: list[dict] = []
    derivable: bool = True
    note: str | None = None


class ActionItemOut(BaseModel):
    number: int
    action: str
    responsible: str
    deadline: str  # human label: "Immediately" / "Today" / "By DD-Mon-YYYY" / "Not set"
    deadline_date: str | None = None  # machine-readable ISO date, for API consumers
    priority: str
    occurrence_key: str | None = None
    action_original: str | None = None  # the deterministic action text, if the narrator overlaid a rewrite


class RejectedField(BaseModel):
    field: str
    reason: str
    action_number: int | None = None
    category: str | None = None
    callout: int | None = None


class NarrativeValidation(BaseModel):
    status: Literal["not_required", "passed", "rejected", "unavailable", "narration_failed"]
    reviewed_fields: int
    rejected_fields: list[RejectedField]


class SummaryResponse(BaseModel):
    property: str
    as_of: str
    categories: list[CategoryOut]
    action_list: list[ActionItemOut]
    markdown_report: str
    banner: str | None = None
    glance_callouts: list[dict] = []
    unique_item_count: int | None = None
    warnings: list[str] = []
    needs_review: bool = False
    validation: NarrativeValidation
    overdue_count: int | None = None
    approval_ageing: dict = {}
    city: str | None = None
    hotel_name: str | None = None
    hotel_code: str | None = None
    calculation_date: str | None = None
    source_report_date: str | None = None
    source_period: str | None = None
    intro_text: str | None = None
    category_notes: dict[str, str] = {}
    banner_original: str | None = None  # the deterministic banner, if the narrator overlaid a rewrite
