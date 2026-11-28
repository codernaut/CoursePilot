from pydantic import BaseModel


class FigureOut(BaseModel):
    """A figure shown next to a cited passage; ``url`` serves the PNG (same origin)."""

    id: str
    url: str
    caption: str | None
    page: int | None
    slide_number: int | None
    width: int
    height: int
