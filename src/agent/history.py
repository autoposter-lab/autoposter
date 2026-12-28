"""Рабочая история одной темы. Полный текст переписки остаётся в jobs."""

import json
from dataclasses import dataclass, field, replace

from pydantic_ai import RunContext
from pydantic_ai.capabilities import CompactionRequest, CompactionResult, NativeCompaction
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
)


def blocks(document: dict | None) -> dict:
    return {"current_blocks": dict(enumerate(document["content"], 1)) if document else {}}


@dataclass
class History:
    messages: list[ModelMessage] = field(default_factory=list)
    document_changed: bool = True
    # Только ответы поискового API. Ссылки из произвольного текста не дают права на загрузку.
    sources: list[str] = field(default_factory=list)
    materials: dict | None = None

    @classmethod
    def load(cls, data: bytes, changed: bool) -> "History":
        messages = ModelMessagesTypeAdapter.validate_json(data)
        metadata = (messages[-1].metadata or {}) if messages else {}
        return cls(
            messages, changed, metadata.pop("search_sources", []), metadata.pop("materials", None)
        )

    def dump(self) -> bytes:
        # Формат истории совместим с прежними версиями. Метаданные не входят в запрос.
        messages = self.messages.copy()
        if messages:
            last = messages[-1]
            metadata = {
                **(last.metadata or {}),
                "search_sources": self.sources,
                "materials": self.materials,
            }
            messages[-1] = replace(last, metadata=metadata)
        return ModelMessagesTypeAdapter.dump_json(messages)

    def append(self, prompt: str, answer: str) -> None:
        # В следующем задании нужны результат правки и ответ автору. Промежуточные
        # запросы, страницы и выдержки из файлов остаются в пределах одного запуска.
        self.messages.extend(
            [
                ModelRequest.user_text_prompt(prompt),
                ModelResponse(parts=[TextPart(answer)]),
            ]
        )


@dataclass(kw_only=True)
class PostCompaction(NativeCompaction):
    full_task: dict
    task: dict

    async def compact_history(
        self, ctx: RunContext, request: CompactionRequest
    ) -> CompactionResult | None:
        result = await super().compact_history(ctx, request)
        if result is None or result.kept_from is None:
            return result
        # Перед первым вызовом модели остаётся просьба автора. При сжатии между
        # вызовами инструментов она уже попала в резюме вместе с постом и файлами.
        missing = self.full_task
        if isinstance(result.messages[result.kept_from], ModelRequest):
            missing = {key: value for key, value in self.full_task.items() if key not in self.task}
        if missing:
            current = json.dumps(missing, ensure_ascii=False)
            result.messages.insert(result.kept_from, ModelRequest.user_text_prompt(current))
            result.kept_from += 1
        return result
