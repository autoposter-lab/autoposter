# Развёртывание Autoposter на тестовом сервере

GitHub Actions проверяет PR и собирает образ. После успешного прогона для `main` образ получает в GHCR тег коммита `sha-<SHA>`. Перед выставлением тега `main` [runner на тестовом сервере](../runner/README.md) проверяет, совпадает ли проверенный коммит с вершиной `main`. Статус `Tests and Docker image` можно сделать обязательным для PR в `main`.

## Первый запуск

1. Скопируйте `compose.yaml` и `update.sh` из этого каталога в `/home/codevryn/autoposter-test` на `hseai_project_test_server`. Создайте каталог с правами `0700` и сохраните `update.sh` исполняемым. Для обновлений нужны Docker Compose и `flock`, команды выполняются от `codevryn`.
2. Перенесите настройки бота из локального `.env` в серверный `.env` с правами `0600`. Сгенерируйте пароль базы через `openssl rand -hex 32` и укажите его в `POSTGRES_PASSWORD`. Compose использует этот пароль для PostgreSQL и формирует `DATABASE_URL` для бота и миграций. PostgreSQL хранит данные в томе Compose и принимает подключения внутри сети проекта.
3. Проверьте доступ из контейнера к Telegram и OpenAI. При необходимости задайте `TELEGRAM_PROXY_URL` и `OPENAI_PROXY_URL` с адресами доступных прокси. Имя `host.docker.internal` указывает из контейнера на хост Docker. Проверьте, что тот же токен Telegram используется только одним экземпляром бота.
4. Создайте отдельный каталог для учётных данных GHCR и войдите в реестр с токеном classic с правом `read:packages` и доступом к пакету Autoposter. Команды для сеанса Bash на сервере:

   ```bash
   cd /home/codevryn/autoposter-test
   install -d -m 0700 registry
   export DOCKER_CONFIG="$PWD/registry"
   read -rp 'GitHub user: ' registry_user
   read -rsp 'GHCR token: ' registry_token
   printf '\n'
   printf '%s' "$registry_token" | docker login ghcr.io -u "$registry_user" --password-stdin
   unset registry_token
   chmod 0600 "$DOCKER_CONFIG/config.json"
   ./update.sh
   ```

   Для проверки заранее загруженного образа используйте `./update.sh --local IMAGE`. Этот режим позволяет проверить ветку до публикации тега `main`.
5. Проверьте команду `/drafts` из чата редактора и создайте тестовый черновик, чтобы проверить генерацию. При включённой публикации используйте отдельный тестовый канал.

## Автоматические обновления

После первого запуска установите файлы `autoposter-test-update.service` и `autoposter-test-update.timer` в `/etc/systemd/system`. Для установки системного таймера нужны права администратора сервера.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now autoposter-test-update.timer
systemctl list-timers autoposter-test-update.timer
journalctl -u autoposter-test-update.service -n 50
```

Скрипт определяет digest образа по тегу `main` и выполняет обновление только при появлении новой версии. Для изменения схемы он останавливает бота, сохраняет дамп в `backups/` и запускает миграции из выбранного образа. Compose проверяет, что бот получает ответы на опрос Telegram и читает PostgreSQL. Имена текущего и предыдущего образов хранятся в `state/current-image` и `state/previous-image`. Удаляйте старые резервные копии по принятому сроку хранения.

При неудачном обновлении скрипт останавливает новый контейнер и проверяет, подходит ли текущая схема базы предыдущему образу. При совместимой схеме он пытается запустить предыдущий образ. Неудачный digest сохраняется в `state/blocked-image`, таймер ждёт другого образа. После устранения причины повторите запуск вручную через `./update.sh --local IMAGE`. При прерывании скрипта следующий запуск продолжает обновление образа из `state/pending-image`.

Для ручного отката остановите таймер и дождитесь завершения активного обновления. Вернуть предыдущий образ безопасно при совместимой схеме базы. Если ошибка произошла во время или после миграции, сначала проверьте состояние базы и решите, нужен ли восстановленный дамп. Восстановление дампа может удалить данные, записанные после резервной копии.
