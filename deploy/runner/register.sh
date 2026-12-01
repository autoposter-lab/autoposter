#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

registration_token=
IFS= read -rsp 'Одноразовый токен регистрации GitHub: ' registration_token
printf '\n' >&2
if [[ -z "$registration_token" ]]; then
  printf '%s\n' 'Токен регистрации пуст.' >&2
  exit 1
fi

printf '%s\n' "$registration_token" |
  docker compose run --rm --no-deps -T --entrypoint bash runner -ec '
    umask 077
    IFS= read -r token
    ACTIONS_RUNNER_INPUT_TOKEN="$token" ./config.sh --unattended \
      --url https://github.com/autoposter-lab/autoposter \
      --name hseai-autoposter-publish --labels autoposter-publish
  '
unset registration_token

docker compose up -d runner
