from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Expected(Strict):
    status: Literal["succeeded", "partial", "failed", "timed_out"] = "succeeded"
    outcome: str | None = None
    error_category: str | None = None
    min_places: int = Field(default=0, ge=0)
    exact_places: int | None = Field(default=None, ge=0)
    min_stops: int = Field(default=0, ge=0)
    require_citation: bool = False
    new_places: bool = False
    no_repeats: bool = False


class Turn(Strict):
    text: str = Field(min_length=1, max_length=16000)
    expected: Expected


class RouteFixture(Strict):
    kind: Literal["answer", "clarify", "search", "nearby", "plan"]
    keyword: str = "咖啡馆"
    agent: Literal["places", "dining", "activity"] = "dining"
    quantity: int = Field(default=3, ge=1, le=40)
    anchor: str = ""
    area_count: int = Field(default=2, ge=1, le=3)
    combine: bool = False
    more: bool = False
    mode: Literal["walking", "transit", "driving"] = "walking"
    return_trip: bool = False


class Case(Strict):
    id: str = Field(pattern=r"^[a-z0-9_-]+$")
    category: str
    city: str
    turns: list[Turn] = Field(min_length=1, max_length=3)
    fixture: list[RouteFixture] = Field(min_length=1, max_length=3)
    fault: str = ""
    knowledge: str = ""
    live: bool = True
