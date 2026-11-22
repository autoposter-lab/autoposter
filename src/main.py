import asyncio
import logging
from contextlib import suppress
from functools import partial

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.fsm.storage.memory import MemoryStorage
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from src.application.drafts import DraftService, DraftWorker
from src.bot.telegram import build_router, notify_result
from src.integrations.llm.grounded import OpenAIGrounding
from src.integrations.llm.openai import PROMPT_VERSION, SERIES_PROMPT_VERSION, OpenAIDraftGenerator
from src.repository.postgres import PostgresDraftRepository
from src.settings import Settings


logger = logging.getLogger(__name__)


async def run_generation(worker: DraftWorker, repository: PostgresDraftRepository) -> None:
    while True:
        try:
            # При потере связи результат записи мог остаться неизвестным.
            # Возобновляем очередь, а начатые попытки оставляем для явного повтора.
            await repository.interrupt_running()
            await worker.run()
        except (InterfaceError, OperationalError) as error:
            logger.warning("generation_storage_retry error=%s", type(error).__name__)
            await asyncio.sleep(2)


async def run(settings: Settings) -> None:
    engine = create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        hide_parameters=True,
    )
    try:
        repository = PostgresDraftRepository(engine)
        bot = Bot(
            token=settings.telegram_bot_token.get_secret_value(),
            session=AiohttpSession(proxy=settings.telegram_proxy_url or None),
        )
        async with bot, AsyncOpenAI(
            api_key=settings.openai_api_key.get_secret_value(),
            timeout=settings.openai_timeout_seconds,
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(proxy=settings.openai_proxy_url or None),
        ) as client:
            dispatcher = Dispatcher(storage=MemoryStorage())
            dispatcher.include_router(build_router(
                DraftService(repository), settings.telegram_editor_ids, series_service=repository,
            ))

            generator = OpenAIDraftGenerator(
                client, settings.openai_model, context_tokens=settings.openai_context_tokens,
            )
            worker = DraftWorker(
                repository,
                generator,
                partial(notify_result, bot),
                prompt_version=PROMPT_VERSION,
                model_name=settings.openai_model,
                series_prompt_version=SERIES_PROMPT_VERSION,
                grounding=OpenAIGrounding(
                    client, settings.openai_model, context_tokens=settings.openai_context_tokens,
                ),
            )

            async with asyncio.TaskGroup() as tasks:
                background = tasks.create_task(run_generation(worker, repository))
                try:
                    await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False)
                finally:
                    background.cancel()
    finally:
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings()
    except ValidationError as error:
        fields = ", ".join(sorted({str(item["loc"][0]).upper() for item in error.errors()}))
        raise SystemExit(f"Проверь настройки: {fields}. Пример есть в .env.example.") from None
    except SettingsError:
        raise SystemExit("Проверь формат переменных окружения по .env.example.") from None

    with suppress(KeyboardInterrupt):
        asyncio.run(run(settings))


if __name__ == "__main__":
    main()
