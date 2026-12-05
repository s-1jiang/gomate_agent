from typing import Literal

from pydantic import Field, model_validator

from app.schemas.itinerary import Strict, Transport

ResearchTopic = Literal["activities", "opening", "reservation", "accessibility"]


class ResearchTarget(Strict):
    poi_id: str = Field(min_length=1, max_length=200)
    topics: list[ResearchTopic] = Field(min_length=1, max_length=4)


class ResearchPlan(Strict):
    targets: list[ResearchTarget] = Field(default_factory=list, max_length=6)


class ResearchFinding(Strict):
    poi_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=350)
    evidence_ids: list[str] = Field(min_length=1, max_length=3)


class ResearchAssessment(Strict):
    findings: list[ResearchFinding] = Field(default_factory=list, max_length=18)
    unknowns: list[str] = Field(default_factory=list, max_length=6)
    followup: ResearchTarget | None = None


class ResearchCorrection(Strict):
    finding_index: int = Field(ge=0, le=17)
    finding: ResearchFinding | None = None


class ResearchRepair(Strict):
    corrections: list[ResearchCorrection] = Field(default_factory=list, max_length=18)


class TransportStrategy(Strict):
    mode: Transport
    preference: Literal["requested", "fastest", "least_walking"] = "requested"
    compare_short_walk: bool = False

    @model_validator(mode="after")
    def check_comparison(self):
        if self.mode != "transit" and self.compare_short_walk:
            raise ValueError("Only public transit can compare permitted short walking connections")
        return self
