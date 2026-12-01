# GitHub Actions runner на тестовом сервере

GitHub выполняет проверки и собирает образ для `main`. Задание `Publish main image` запускается на `hseai_project_test_server`. Оно ставит тег `main` на уже загруженный в GHCR образ, если проверенный коммит всё ещё является вершиной `main`. Тестовый бот получает образ по этому тегу через [свой механизм обновления](../test/README.md).

Runner запускается в отдельном контейнере без сокета Docker и файлов бота. Для работы нужны Docker Compose и исходящий HTTPS к GitHub Actions, GitHub API и GHCR. Используйте один runner с меткой `autoposter-publish`, чтобы задания выставляли тег по очереди. Для заданий PR workflow использует машины GitHub. Доступ к изменению workflow в приватном репозитории следует предоставлять участникам, которым доверяем запуск кода на runner.

## Установка

1. Создайте на `hseai_project_test_server` каталог `~/autoposter-runner` с правами `0700`. Скопируйте в него `compose.yaml` и `register.sh` из этого каталога.
2. Откройте [настройки runners репозитория](https://github.com/autoposter-lab/autoposter/settings/actions/runners). Нажмите **New self-hosted runner**, выберите **Linux** и **x64**, затем скопируйте только значение `--token` из команды `config.sh`.
3. На сервере выполните `cd ~/autoposter-runner && bash register.sh` и введите токен в приглашении. Ввод не отображается. Регистрация хранится в томе Compose `runner-home`, а Docker запускает контейнер снова при перезапуске сервера.
4. Выполните `docker compose logs --tail=50 runner` из каталога установки. Строка `Listening for Jobs` подтверждает подключение. В настройках репозитория `hseai-autoposter-publish` должен быть в статусе `Idle` с меткой `autoposter-publish`.

Для остановки используйте `docker compose stop runner`, для возобновления `docker compose up -d runner`. Сохраните том `runner-home`, чтобы контейнер использовал существующую регистрацию.
