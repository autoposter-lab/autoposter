from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def _safe_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Текст содержит недопустимый символ.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Текст содержит недопустимый символ.") from None
    return value


def _nonempty(value: str) -> str:
    if not value.strip():
        raise ValueError("Нужен непустой текст.")
    return value


SafeText = Annotated[str, AfterValidator(_safe_text)]
NonEmptyText = Annotated[SafeText, AfterValidator(_nonempty)]
PositiveNumber = Annotated[int, Field(gt=0)]


class GroundingModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SourceFragment(GroundingModel):
    number: PositiveNumber
    label: NonEmptyText
    text: NonEmptyText
    origin: SafeText | None = None


class RequiredFact(GroundingModel):
    number: PositiveNumber
    text: NonEmptyText
    source_number: PositiveNumber | None = None


class MaterialSet(GroundingModel):
    fragments: Annotated[tuple[SourceFragment, ...], Field(min_length=1)]
    facts: tuple[RequiredFact, ...] = ()

    @model_validator(mode="after")
    def check_numbers(self) -> Self:
        if any(fragment.number != number for number, fragment in enumerate(self.fragments, 1)):
            raise ValueError("Нумерация фрагментов должна идти подряд с единицы.")
        for number, fact in enumerate(self.facts, 1):
            if fact.number != number:
                raise ValueError("Нумерация обязательных сведений должна идти подряд с единицы.")
            if fact.source_number is not None and fact.source_number > len(self.fragments):
                raise ValueError("Укажи номер существующего фрагмента.")
        return self


class FindingStatus(StrEnum):
    SUPPORTED = "supported"
    MISSING = "missing"
    CONFLICTING = "conflicting"
    UNSUPPORTED = "unsupported"


class Evidence(GroundingModel):
    source_number: PositiveNumber
    quote: SafeText


class ClaimFinding(GroundingModel):
    claim: NonEmptyText
    status: FindingStatus
    evidence: tuple[Evidence, ...]
    question: SafeText | None


class FactFinding(GroundingModel):
    number: PositiveNumber
    status: FindingStatus
    evidence: tuple[Evidence, ...]
    question: SafeText | None


class GroundingReport(GroundingModel):
    claims: tuple[ClaimFinding, ...]
    facts: tuple[FactFinding, ...]


class GroundedCandidate(GroundingModel):
    text: SafeText
    evidence: tuple[Evidence, ...]
    questions: tuple[SafeText, ...]


class GroundingRound(GroundingModel):
    candidate: GroundedCandidate
    report: GroundingReport | None = None
    validated: bool = False
