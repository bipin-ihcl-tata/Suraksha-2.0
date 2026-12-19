from pydantic import BaseModel


class SummaryRequest(BaseModel):
    file_url: str
    property_code: str


class CategoryOut(BaseModel):
    name: str
    count: int
    risk: str
    items: list[dict] = []


class ActionItemOut(BaseModel):
    number: int
    action: str
    responsible: str
    deadline: str
    priority: str


class SummaryResponse(BaseModel):
    property: str
    as_of: str
    categories: list[CategoryOut]
    action_list: list[ActionItemOut]
    markdown_report: str
