import re
from collections.abc import Iterator

from pydantic import ValidationError

from src.application.grounding_models import (
    ClaimFinding,
    FactFinding,
    FindingStatus,
    GroundingReport,
    MaterialSet,
    RequiredFact,
    SourceFragment,
)
from src.application.models import MAX_TELEGRAM_CHARS


FRAGMENTS_PROMPT = (
    "Пришли каждый фрагмент одним сообщением. Начни с номера и названия, "
    "а со второй строки вставь точный текст. Используй такой формат.\n\n"
    "/source 1 | Объявление\n"
    "Текст объявления\n\n"
    "Если требуется, после названия добавь ещё один разделитель | и укажи источник или ссылку. "
    "Тот же номер заменит фрагмент, следующий номер добавит новый. "
    "Длинный источник можно разбить на несколько фрагментов. Когда закончишь, отправь /facts."
)
FACTS_PROMPT = (
    "Перечисли сведения, которые должны войти в пост. В первой строке укажи номер сведения, "
    "а при необходимости через пробел укажи номер исходного фрагмента. "
    "Со второй строки напиши само сведение. Используй такой формат.\n\n"
    "/fact 1 1\n"
    "Встреча начинается в 10:00.\n\n"
    "Тот же номер заменит сведение, следующий номер добавит новое. "
    "Отправь /done, чтобы сверить задание, даже если обязательных сведений нет. "
    "Команда /sources вернёт к фрагментам."
)
FINDING_STATUS_TEXT = {
    FindingStatus.SUPPORTED: "Подтверждено",
    FindingStatus.MISSING: "Не хватает сведений",
    FindingStatus.CONFLICTING: "Источники противоречат друг другу",
    FindingStatus.UNSUPPORTED: "Черновик расходится с материалами",
}
FINDING_QUESTION = {
    FindingStatus.MISSING: "Что нужно указать в пункте «{subject}» и какой источник это подтверждает?",
    FindingStatus.CONFLICTING: "Какие из приведённых сведений верны для пункта «{subject}»?",
}


def _entry_number(raw: str, count: int, label: str) -> int:
    number = int(raw)
    if not 1 <= number <= count + 1:
        if not count:
            raise ValueError(f"Укажи номер 1 для первого {label}.")
        raise ValueError(f"Для замены {label} укажи его номер, для добавления укажи номер {count + 1}.")
    return number


def _validation_message(error: ValidationError) -> str:
    first = error.errors(include_input=False)[0]
    return str(first.get("ctx", {}).get("error", first["msg"]))


def parse_fragment(message: str, count: int) -> SourceFragment:
    header, separator, body = message.partition("\n")
    fields = header.split("|", 2)
    command = re.fullmatch(r"/source[ \t]+([0-9]+)[ \t]*", fields[0])
    if not separator or command is None or len(fields) < 2:
        raise ValueError("Используй /source номер | название и пришли текст со второй строки.")
    number = _entry_number(command[1], count, "фрагмента")
    label = fields[1].strip()
    origin = (fields[2].strip() or None) if len(fields) > 2 else None
    try:
        return SourceFragment(number=number, label=label, text=body, origin=origin)
    except ValidationError as error:
        raise ValueError(_validation_message(error)) from None


def parse_fact(message: str, count: int, fragment_count: int) -> RequiredFact:
    header, separator, body = message.partition("\n")
    command = re.fullmatch(r"/fact[ \t]+([0-9]+)(?:[ \t]+([0-9]+))?[ \t\r]*", header)
    if not separator or command is None:
        raise ValueError("Используй /fact номер или /fact номер номер_фрагмента и напиши сведение со второй строки.")
    number = _entry_number(command[1], count, "сведения")
    source_number = int(command[2]) if command[2] is not None else None
    if source_number is not None and not 1 <= source_number <= fragment_count:
        raise ValueError("Укажи номер существующего фрагмента.")
    try:
        return RequiredFact(number=number, text=body, source_number=source_number)
    except ValidationError as error:
        raise ValueError(_validation_message(error)) from None


def chunks(text: str) -> Iterator[str]:
    start = width = 0
    for index, character in enumerate(text):
        units = 2 if ord(character) > 0xFFFF else 1
        if width + units > MAX_TELEGRAM_CHARS:
            yield text[start:index]
            start, width = index, 0
        width += units
    if start < len(text):
        yield text[start:]


def _source_title(fragment: SourceFragment) -> str:
    title = f"Фрагмент №{fragment.number}. {fragment.label}"
    if fragment.origin:
        title += f"\nИсточник\n{fragment.origin}"
    return title


def _fact_title(fact: RequiredFact) -> str:
    return f"Обязательное сведение №{fact.number}. {fact.text}"


def format_materials(materials: MaterialSet) -> str:
    blocks = ["Исходные материалы"]
    blocks.extend(f"{_source_title(fragment)}\n\n{fragment.text}" for fragment in materials.fragments)
    for fact in materials.facts:
        title = _fact_title(fact)
        if fact.source_number is not None:
            title += f"\nПривязано к фрагменту №{fact.source_number}"
        blocks.append(title)
    return "\n\n".join(blocks)


def _format_finding(
    title: str, subject: str, finding: ClaimFinding | FactFinding, fragments: dict[int, SourceFragment]
) -> str:
    lines = [title, FINDING_STATUS_TEXT[finding.status]]
    question = (finding.question or "").strip()
    if not question and finding.status in FINDING_QUESTION:
        question = FINDING_QUESTION[finding.status].format(subject=subject)
    if question:
        lines.append(f"Вопрос\n{question}")
    for evidence in finding.evidence:
        fragment = fragments[evidence.source_number]
        lines.append(f"{_source_title(fragment)}\n«{evidence.quote}»")
    return "\n".join(lines)


def format_report(report: GroundingReport, materials: MaterialSet) -> str:
    facts = {fact.number: fact for fact in materials.facts}
    fragments = {fragment.number: fragment for fragment in materials.fragments}
    blocks = ["Отчёт о проверке по материалам"]
    blocks.extend(
        _format_finding(_fact_title(facts[finding.number]), facts[finding.number].text, finding, fragments)
        for finding in sorted(report.facts, key=lambda finding: finding.number)
    )
    blocks.extend(
        _format_finding(f"Утверждение. {finding.claim}", finding.claim, finding, fragments)
        for finding in report.claims
    )
    if not report.claims and not report.facts:
        blocks.append("В этом варианте проверка не выделила утверждений для сверки с источниками.")
    return "\n\n".join(blocks)
