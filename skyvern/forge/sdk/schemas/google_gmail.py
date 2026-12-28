from pydantic import BaseModel


class GmailLabelChoice(BaseModel):
    # What the step stores: a system label's ID, or another label's full name.
    value: str
    name: str


class ListGmailLabelsResponse(BaseModel):
    labels: list[GmailLabelChoice]
