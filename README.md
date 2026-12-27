# Autoposter

Закрытый пилот Telegram-бота. Каждая тема личного чата содержит один пост. Решение об отправке принимает автор. Для разработки используйте вымышленные материалы и отдельного тестового бота.

## Локальный запуск

Нужны Docker Compose, Python 3.13 и uv. Скопируйте .env.example в .env.mvp и запустите `docker compose --env-file .env.mvp up --build`. Проверка базы доступна по http://127.0.0.1:8088/health. Без ключей можно проверить установку. Для MVP нужна новая база, перенос данных из прототипа не поддерживается.

## Проверки

Выполните `uv sync --locked`, `uv run ruff check src tests` и `uv run mypy src`. Укажите TEST_DATABASE_URL для отдельной одноразовой базы PostgreSQL 17 с pgvector, например `postgresql+psycopg://postgres:local@localhost:55432/mvp_test`. Выполните `uv run pytest`. Тесты очищают данные в этой базе. Без переменной проверки PostgreSQL пропускаются.

## Первый запуск тестового бота

Включите темы личного чата в BotFather. Укажите в .env.mvp токен AP_TOKEN, имя без @ в AP_USERNAME, массив числовых AP_ADMINS, случайный секрет AP_WEBHOOK_SECRET и публичный HTTPS-адрес AP_URL без пути. Заполните AP_CONTACT и AP_RETENTION. Для генерации нужен AP_API_KEY. После настройки HTTPS команда `docker compose --env-file .env.mvp run --rm web python -m src.onboarding` меняет описание, меню и вебхук указанного бота. Не используйте рабочего бота для тестов.

Администратор вводит /grant_access, выбирает человека и подтверждает выбор. Автор запускает бота командой /start. Справка доступна по /help.
