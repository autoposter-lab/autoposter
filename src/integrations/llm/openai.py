import json
from dataclasses import asdict

from openai import APIError, APITimeoutError, AsyncOpenAI
from pydantic import BaseModel, ValidationError

from src.application.models import DraftRequest, GenerationError, GenerationResult
from src.application.series_models import SeriesContext
from src.integrations.llm.prompts import (
    SERIES_INSTRUCTIONS,
    SERIES_PROMPT_VERSION as SERIES_PROMPT_VERSION,
    require_capacity,
    serialize,
    series_payload,
)


PROMPT_VERSION = "draft-v1"
SERIES_OUTPUT_TOKENS = 8192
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
SERIES_DRAFT_INSTRUCTIONS = f"{DRAFT_INSTRUCTIONS}\n\n{SERIES_INSTRUCTIONS}"


class DraftOutput(BaseModel):
    text: str


class OpenAIDraftGenerator:
    def __init__(self, client: AsyncOpenAI, model: str, *, context_tokens: int = 65536) -> None:
        self.client = client
        self.model = model
        self.context_tokens = context_tokens

    async def generate(
        self,
        request: DraftRequest,
        *,
        previous_text: str | None = None,
        series: SeriesContext | None = None,
    ) -> GenerationResult:
        task = asdict(request)
        task.pop("materials")
        if previous_text is not None:
            task["previous_text"] = previous_text

        if series is None:
            data = json.dumps(task, ensure_ascii=False)
            instructions = DRAFT_INSTRUCTIONS
            output_options = {}
        else:
            data = serialize({"task": task, **series_payload(series)})
            instructions = SERIES_DRAFT_INSTRUCTIONS
            output_options = {"max_output_tokens": SERIES_OUTPUT_TOKENS}
            require_capacity(
                data,
                instructions,
                DraftOutput,
                SERIES_OUTPUT_TOKENS,
                context_tokens=self.context_tokens,
                purpose="подготовке черновика серии",
                series=True,
            )

        try:
            response = await self.client.responses.parse(
                model=self.model,
                instructions=instructions,
                input=data,
                text_format=DraftOutput,
                store=False,
                **output_options,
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
