import asyncio
import logging
from collections.abc import Awaitable, Callable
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
from src.application.publication import PublicationWorker, ReviewWorker
from src.application.publication_models import DestinationError
from src.bot.telegram import build_router, notify_result
from src.bot.telegram.publication import notify_release
from src.health import track_polling
from src.integrations.llm.grounded import OpenAIGrounding
from src.integrations.llm.openai import PROMPT_VERSION, SERIES_PROMPT_VERSION, OpenAIDraftGenerator
from src.integrations.telegram.publication import PublicationSession, TelegramPublisher
from src.repository.postgres import PostgresDraftRepository
from src.repository.publication import PostgresPublicationRepository
from src.settings import Settings


logger = logging.getLogger(__name__)


async def _run_with_db_recovery(
    work: Callable[[], Awaitable[None]],
    recover: Callable[[], Awaitable[None]],
    label: str,
) -> None:
    while True:
        try:
            await recover()
            await work()
        except (InterfaceError, OperationalError) as error:
            logger.warning("%s_storage_retry error=%s", label, type(error).__name__)
            await asyncio.sleep(2)


async def run_generation(worker: DraftWorker, repository: PostgresDraftRepository) -> None:
    # При потере связи результат записи мог остаться неизвестным.
    # Возобновляем очередь, а начатые попытки оставляем для явного повтора.
    await _run_with_db_recovery(worker.run, repository.interrupt_running, "generation")


async def run(settings: Settings) -> None:
    engine = create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        hide_parameters=True,
    )
    try:
        repository = PostgresDraftRepository(engine)
        channel_id = settings.telegram_test_channel_id
        personal_channels = settings.telegram_personal_channels
        publication_enabled = personal_channels or channel_id is not None
        proxy = settings.telegram_proxy_url or None
        session = (
            PublicationSession(channel_id=channel_id, proxy=proxy)
            if publication_enabled else AiohttpSession(proxy=proxy)
        )
        if settings.polling_health_file is not None:
            track_polling(session, settings.polling_health_file)

        bot = Bot(token=settings.telegram_bot_token.get_secret_value(), session=session)
        publications = PostgresPublicationRepository(engine, channel_id) if publication_enabled else None
        publisher = (
            TelegramPublisher(bot, channel_id, timeout=settings.telegram_publication_timeout_seconds)
            if publication_enabled else None
        )
        async with bot, AsyncOpenAI(
            api_key=settings.openai_api_key.get_secret_value(),
            timeout=settings.openai_timeout_seconds,
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(proxy=settings.openai_proxy_url or None),
        ) as client:
            destination = await publisher.verify_destination() if publisher is not None and not personal_channels else None
            dispatcher = Dispatcher(storage=MemoryStorage())
            dispatcher.include_router(build_router(
                DraftService(repository),
                settings.telegram_editor_ids,
                series_service=repository,
                publication_service=publications,
                destination=destination,
                destination_verifier=publisher if personal_channels else None,
            ))

            generator = OpenAIDraftGenerator(
                client, settings.openai_model, context_tokens=settings.openai_context_tokens,
            )
            grounding = OpenAIGrounding(
                client, settings.openai_model, context_tokens=settings.openai_context_tokens,
            )
            worker = DraftWorker(
                repository,
                generator,
                partial(notify_result, bot, publication_enabled=publication_enabled),
                prompt_version=PROMPT_VERSION,
                model_name=settings.openai_model,
                series_prompt_version=SERIES_PROMPT_VERSION,
                grounding=grounding,
            )

            async with asyncio.TaskGroup() as tasks:
                background = [tasks.create_task(run_generation(worker, repository))]
                if publications is not None and publisher is not None:
                    delivery = PublicationWorker(
                        publications,
                        publisher,
                        partial(notify_release, bot),
                        poll_seconds=settings.telegram_publication_poll_seconds,
                    )
                    reviews = ReviewWorker(publications, grounding)
                    background.extend((
                        tasks.create_task(_run_with_db_recovery(
                            delivery.run, publications.recover_sending, "publication",
                        )),
                        tasks.create_task(_run_with_db_recovery(
                            reviews.run, publications.recover_reviews, "publication_review",
                        )),
                    ))
                try:
                    await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False)
                finally:
                    for task in background:
                        task.cancel()
    finally:
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings()
    except ValidationError as error:
        fields = ", ".join(sorted({
            str(item["loc"][0]).upper() if item["loc"] else "РЕЖИМ ПУБЛИКАЦИИ"
            for item in error.errors()
        }))
        raise SystemExit(f"Проверь настройки: {fields}. Пример есть в .env.example.") from None
    except SettingsError:
        raise SystemExit("Проверь формат переменных окружения по .env.example.") from None

    with suppress(KeyboardInterrupt):
        try:
            asyncio.run(run(settings))
        except DestinationError as error:
            raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
