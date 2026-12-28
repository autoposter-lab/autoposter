import asyncio

from aiogram import Bot
from aiogram.methods.base import TelegramMethod
from aiogram.types import (
    BotCommand,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    WebAppInfo,
)
from aiogram.types import InlineKeyboardButton as Button

from .config import settings
from .db import run

DESCRIPTION = """Помогу написать пост и отправлю его в канал, когда вы решите.

Нажимая «Запустить», вы соглашаетесь на передачу в OpenAI ваших запросов, нужных для ответа материалов чата и текстов из архива канала. При поиске в интернете сведения из них могут попасть в запрос к поисковым сервисам. Для работы без веб-поиска напишите «Без интернета».

Чтобы прекратить обработку и удалить свои данные из Autoposter, введите /reset."""

WELCOME = """Привет! О чём будет пост?

Напишите пару строк, и я набросаю черновик. Файлы и ссылки можно прислать сюда же.
Чтобы оставить свой текст как есть, начните с кнопки «Создать пост».

Запросы обрабатывает OpenAI. Для работы без веб-поиска напишите «Без интернета». Удалить свои данные можно через /reset."""

HELP = """/new открывает тему для следующего поста. Для своего текста отправьте /post вместе с текстом или перед ним. Команда /cancel отменяет ввод текста или даты.
В теме поста можно попросить «Найди актуальную документацию и добавь ссылку в пост». Поисковый запрос может включать сведения из чата, файлов и архива.
Пришлите ссылку и напишите «Выбери три совета для начинающих и сделай из них короткий пост. Ссылку оставь в конце».
Отправляйте TXT, Markdown, текстовый PDF, JPEG, PNG или WebP. Читатели увидят только вложения, выбранные в редакторе.
В «Моём канале» загрузите result.json и спросите «Что мы писали про B-tree?».
Нажмите «Опубликовать», проверьте пост и канал. Выберите «Сейчас» или «Запланировать» и подтвердите время. До отправки её можно отменить в «Запланированных». Для повторной отправки откройте «Опубликованные».
/reset удалит данные из сервиса после подтверждения."""

COMMANDS = [
    BotCommand(command="start", description="Начать работу"),
    BotCommand(command="new", description="Открыть тему для нового поста"),
    BotCommand(command="post", description="Создать пост из своего текста"),
    BotCommand(command="cancel", description="Отменить ввод текста или даты"),
    BotCommand(command="help", description="Как пользоваться ботом"),
    BotCommand(command="reset", description="Удалить свои данные после подтверждения"),
]


class SetMySettings(TelegramMethod[bool]):
    """В aiogram 3.33 ещё нет метода setMySettings. Меняем только режим тем."""

    __api_method__ = "setMySettings"
    __returning__ = bool
    has_topics_enabled: bool


async def ensure_bot_settings(bot: Bot) -> None:
    me = await bot.get_me()
    if settings.username and (me.username or "").lower() != settings.username.lower():
        raise RuntimeError("AP_USERNAME не совпадает с именем бота для AP_TOKEN.")

    if not me.has_topics_enabled:
        await bot(SetMySettings(has_topics_enabled=True))
    if (await bot.get_my_description()).description != DESCRIPTION:
        await bot.set_my_description(description=DESCRIPTION)
    # Объекты из API также содержат ссылку на экземпляр бота. Сравниваем только данные.
    commands = await bot.get_my_commands()
    if [c.model_dump() for c in commands] != [c.model_dump() for c in COMMANDS]:
        await bot.set_my_commands(commands=COMMANDS)

    if settings.url.startswith("https://"):
        menu = await bot.get_chat_menu_button()
        if (
            not isinstance(menu, MenuButtonWebApp)
            or menu.text != "Мои посты"
            or menu.web_app.url.rstrip("/") != settings.url.rstrip("/")
        ):
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Мои посты", web_app=WebAppInfo(url=settings.url))
            )


def web(label, query=""):
    return Button(text=label, web_app=WebAppInfo(url=settings.url.rstrip("/") + "/" + query))


async def greet(c, bot, user, thread, action):
    owner = user["id"]
    if action == "/start":
        await run(c, "UPDATE users SET started=true WHERE id=:id", id=owner)
    elif not user["started"]:
        await bot.send_message(
            owner, DESCRIPTION + "\nВведите /start.", message_thread_id=thread or None
        )
        return True
    elif action != "/help":
        return False
    text = WELCOME
    if action == "/help":
        text = HELP + "\nУдаление данных после отзыва доступа: " + settings.contact
        if owner in settings.admins:
            text += "\n/grant_access /revoke_access /users"
    buttons = [[Button(text="Создать пост", callback_data="post"), web("Мои посты")]]
    if not user["connected"]:
        buttons.append([Button(text="Подключить канал", callback_data="connect")])
    await bot.send_message(
        owner,
        text,
        message_thread_id=thread or None,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    return True


async def configure():
    if not all(
        (
            settings.url.startswith("https://"),
            settings.webhook_secret,
            settings.token,
            settings.contact,
            settings.retention,
            settings.username,
            settings.admins,
        )
    ):
        raise SystemExit(
            "Укажите HTTPS, токен, имя бота, администраторов, секрет вебхука, контакт и срок хранения."
        )
    async with Bot(settings.token).context() as bot:
        await ensure_bot_settings(bot)
        await bot.set_webhook(
            settings.url.rstrip("/") + "/telegram",
            secret_token=settings.webhook_secret,
            allowed_updates=["message", "callback_query", "channel_post", "edited_channel_post"],
        )


if __name__ == "__main__":
    asyncio.run(configure())
