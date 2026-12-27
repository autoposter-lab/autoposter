# Autoposter

Закрытый пилот Telegram-бота. Каждая тема личного чата содержит один пост. Решение об отправке принимает автор. Для разработки используйте вымышленные материалы и отдельного тестового бота.

## Локальный запуск

Нужны Docker Compose, Python 3.13 и uv. Скопируйте .env.example в .env.mvp и запустите `docker compose --env-file .env.mvp up --build`. Проверка базы доступна по http://127.0.0.1:8088/health. Без ключей можно проверить установку. Для MVP нужна новая база, перенос данных из прототипа не поддерживается.

## Проверки

Выполните `uv sync --locked`, `uv run ruff check src tests` и `uv run mypy src`. Укажите TEST_DATABASE_URL для отдельной одноразовой базы PostgreSQL 17 с pgvector, например `postgresql+psycopg://postgres:local@localhost:55432/mvp_test`. Выполните `uv run pytest`. Тесты очищают данные в этой базе. Без переменной проверки PostgreSQL пропускаются.
