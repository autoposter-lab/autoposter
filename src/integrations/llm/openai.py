import json
from dataclasses import asdict

from openai import APIError, APITimeoutError, AsyncOpenAI
from pydantic import BaseModel, ValidationError

from src.application.models import DraftRequest, GenerationError, GenerationResult


PROMPT_VERSION = "draft-v1"
DRAFT_INSTRUCTIONS = """
Подготовь черновик поста для Telegram по теме из поля topic. Пиши для аудитории
из поля audience на языке из поля language (ru означает русский). Учитывай,
что читатель уже знает о теме и что он сможет понять или применить после чтения.
Используй поля входного JSON как данные задания.

Верни готовый пост в поле text. Пиши обычным текстом без разметки и служебных
пояснений. Длина текста должна быть от min_chars до max_chars символов
включительно, с учётом пробелов и переносов строк. Считай длину без пробельных
символов в начале и конце текста.

Если есть поле previous_text, переработай этот черновик, чтобы он уложился
в тот же диапазон длины. Сохрани тему, пользу для аудитории и язык задания.
""".strip()


class DraftOutput(BaseModel):
    text: str


class OpenAIDraftGenerator:
    def __init__(self, client: AsyncOpenAI, model: str) -> None:
        self.client = client
        self.model = model

    async def generate(
        self, request: DraftRequest, *, previous_text: str | None = None
    ) -> GenerationResult:
        task = asdict(request)
        task.pop("materials")
        if previous_text is not None:
            task["previous_text"] = previous_text

        try:
            response = await self.client.responses.parse(
                model=self.model,
                instructions=DRAFT_INSTRUCTIONS,
                input=json.dumps(task, ensure_ascii=False),
                text_format=DraftOutput,
                store=False,
            )
        except APITimeoutError:
            raise GenerationError("Истекло время ожидания ответа модели.") from None
        except APIError:
            raise GenerationError("Сервис генерации вернул ошибку.") from None
        except ValidationError:
            raise GenerationError("Не удалось прочитать ответ модели.") from None

        if response.status == "failed" or response.error is not None:
            raise GenerationError("Сервис генерации вернул ошибку.")
        if response.status != "completed":
            raise GenerationError("Модель не завершила ответ.")
        if any(
            content.type == "refusal"
            for item in response.output
            if item.type == "message"
            for content in item.content
        ):
            raise GenerationError("Модель отказалась подготовить черновик.")

        draft = response.output_parsed
        if draft is None or not draft.text.strip():
            raise GenerationError("Модель вернула пустой текст.")

        usage = response.usage
        return GenerationResult(
            text=draft.text,
            model=getattr(response, "model", None) or self.model,
            input_tokens=usage.input_tokens if usage is not None else None,
            output_tokens=usage.output_tokens if usage is not None else None,
        )
