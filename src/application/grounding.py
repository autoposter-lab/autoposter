from typing import Protocol

from src.application.grounding_models import (
    FindingStatus,
    GroundedCandidate,
    GroundingReport,
    GroundingRound,
    MaterialSet,
)
from src.application.models import DraftRequest, GenerationError, has_valid_length, normalize_draft
from src.application.series_models import SeriesContext


class GroundingGenerator(Protocol):
    async def write(
        self,
        request: DraftRequest,
        *,
        revision: GroundingRound | None = None,
        correction: str | None = None,
        series: SeriesContext | None = None,
    ) -> GroundedCandidate: ...

    async def verify(self, request: DraftRequest, text: str) -> GroundingReport: ...


class GroundingFailure(GenerationError):
    def __init__(self, reason: str, rounds: tuple[GroundingRound, ...]) -> None:
        super().__init__(reason)
        self.rounds = rounds


async def generate_grounded(
    request: DraftRequest, generator: GroundingGenerator, *, series: SeriesContext | None = None
) -> tuple[str, tuple[GroundingRound, ...]]:
    materials = request.materials
    if materials is None:
        raise GroundingFailure("Для проверки нужны исходные материалы.", ())

    rounds: list[GroundingRound] = []
    correction = None
    series_input = {"series": series} if series is not None else {}
    try:
        # При необходимости даём одну правку, результат которой проверяем заново.
        for _ in range(2):
            candidate = await generator.write(
                request, revision=rounds[-1] if rounds else None, correction=correction, **series_input,
            )
            rounds.append(GroundingRound(candidate=candidate))

            text = normalize_draft(candidate.text)
            report = await generator.verify(request, text)
            rounds[-1] = GroundingRound(candidate=candidate, report=report)
            validate_evidence(report, materials, text)
            rounds[-1] = rounds[-1].model_copy(update={"validated": True})

            if any(
                finding.status in {FindingStatus.MISSING, FindingStatus.CONFLICTING}
                for finding in report.facts
            ) or any(finding.status == FindingStatus.CONFLICTING for finding in report.claims):
                raise GenerationError("Уточни недостающие или противоречивые сведения в материалах.")

            correction = _correction(text, request, report)
            if not correction:
                return text, tuple(rounds)
    except GenerationError as error:
        raise GroundingFailure(str(error), tuple(rounds)) from None

    raise GroundingFailure(
        "Черновик не прошёл проверку после правки. " + (correction or ""),
        tuple(rounds),
    )


def validate_evidence(report: GroundingReport, materials: MaterialSet, text: str) -> None:
    required = {fact.number: fact for fact in materials.facts}
    numbers = {finding.number for finding in report.facts}
    if numbers != required.keys() or len(report.facts) != len(required):
        raise GenerationError("Проверка вернула неполный или повторяющийся список обязательных сведений.")

    if any(finding.claim not in text for finding in report.claims):
        raise GenerationError("Проверка ссылается на утверждение, которого нет в черновике.")

    fragments = {fragment.number: fragment.text for fragment in materials.fragments}
    for finding in (*report.claims, *report.facts):
        cited_sources = {evidence.source_number for evidence in finding.evidence}
        if any(
            not evidence.quote.strip()
            or evidence.quote not in fragments.get(evidence.source_number, "")
            for evidence in finding.evidence
        ):
            raise GenerationError("Проверка вернула цитату или номер, которых нет в сохранённых материалах.")
        if finding.status == FindingStatus.SUPPORTED and not cited_sources:
            raise GenerationError("Проверка подтвердила утверждение без цитаты.")
        if finding.status == FindingStatus.CONFLICTING and len(cited_sources) < 2:
            raise GenerationError("Проверка не указала два фрагмента с противоречащими сведениями.")

    for finding in report.facts:
        expected = required[finding.number].source_number
        if expected is not None and finding.status == FindingStatus.SUPPORTED and not any(
            evidence.source_number == expected for evidence in finding.evidence
        ):
            raise GenerationError("Подтверждение ссылается на другой фрагмент, чем указал редактор.")



def has_supported_claims(report: GroundingReport) -> bool:
    return bool(report.claims) and all(
        finding.status == FindingStatus.SUPPORTED for finding in (*report.claims, *report.facts)
    )


def _correction(text: str, request: DraftRequest, report: GroundingReport) -> str:
    instructions = []
    if not has_valid_length(text, request):
        instructions.append(
            f"Уложись в диапазон от {request.min_chars} до {request.max_chars} символов с пробелами."
        )
    if not report.claims:
        instructions.append("Добавь хотя бы один тезис, подтверждённый исходным фрагментом.")
    elif not has_supported_claims(report):
        instructions.append("Исправь или убери неподтверждённые утверждения и включи обязательные сведения.")
    return " ".join(instructions)
