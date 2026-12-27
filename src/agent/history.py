"""Рабочая история одной темы. Полный текст переписки остаётся в jobs."""

import json
from dataclasses import dataclass, field

from pydantic import TypeAdapter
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

    @classmethod
    def load(cls, data: bytes, changed: bool) -> "History":
        if data.startswith(b"["):
            return cls(ModelMessagesTypeAdapter.validate_json(data), changed)
        history = _history.validate_json(data)
        history.document_changed = changed
        return history

    def dump(self) -> bytes:
        return _history.dump_json(self, exclude={"document_changed"})

    def append(self, prompt: str, answer: str) -> None:
        # В следующем задании нужны результат правки и ответ автору. Промежуточные
        # запросы, страницы и выдержки из файлов остаются в пределах одного запуска.
        self.messages.extend(
            [
                ModelRequest.user_text_prompt(prompt),
                ModelResponse(parts=[TextPart(answer)]),
            ]
        )


_history = TypeAdapter(History)


@dataclass(kw_only=True)
class PostCompaction(NativeCompaction):
    document: dict | None

    async def compact_history(
        self, ctx: RunContext, request: CompactionRequest
    ) -> CompactionResult | None:
        result = await super().compact_history(ctx, request)
        if result is not None and result.kept_from is not None:
            # В резюме могут потеряться номера абзацев, разметка и позиции иллюстраций.
            current = json.dumps(blocks(self.document), ensure_ascii=False)
            result.messages.insert(result.kept_from, ModelRequest.user_text_prompt(current))
            result.kept_from += 1
        return result
