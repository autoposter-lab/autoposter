import { useMutation } from '@tanstack/react-query'
import { Button } from '@telegram-apps/telegram-ui'

import { api } from './api'

type Props = { bound: boolean, refresh: () => Promise<unknown> }

export function Archive({ bound, refresh }: Props) {
  const inspect = useMutation({
    mutationFn: (file: File) => api<{ name: string }>('/archive/inspect', 'POST', file),
  })
  const upload = useMutation({
    mutationFn: (file: File) => api('/archive', 'POST', file),
    onSuccess: async () => {
      inspect.reset()
      await refresh()
    },
  })
  const error = inspect.error ?? upload.error

  return <section>
    <h2>Архив канала</h2>
    <details open={Boolean(error)}>
      <summary>Где взять result.json?</summary>
      <ol>
        <li>На компьютере откройте свой канал в Telegram Desktop.</li>
        <li>Нажмите «⋮» вверху справа и выберите «Экспорт истории канала».</li>
        <li>Выберите формат JSON и нажмите «Экспортировать». Фото и видео можно не скачивать.</li>
        <li>Откройте папку с выгрузкой и загрузите сюда только result.json. История всего аккаунта не нужна.</li>
      </ol>
    </details>
    {inspect.data && inspect.variables ? <>
      <strong>Канал «{inspect.data.name}»</strong>
      {!bound && <p>Если в файле есть публикации, этот канал закрепится за вами.
        Сменить его можно только после удаления всех данных через /reset.</p>}
      <header>
        <Button disabled={upload.isPending} onClick={() => upload.mutate(inspect.variables!)}>
          {bound ? 'Обновить архив' : 'Загрузить'}
        </Button>
        <button disabled={upload.isPending} onClick={() => { inspect.reset(); upload.reset() }}>Отмена</button>
      </header>
    </> : <input type="file" accept=".json,application/json" aria-label="Выберите result.json"
      disabled={inspect.isPending || upload.isPending} onChange={event => {
        const file = event.target.files?.[0]
        if (file) inspect.mutate(file)
        event.target.value = ''
      }} />}
    {inspect.isPending && <p>Проверяем файл…</p>}
    {error && <p role="alert">{error.message}</p>}
  </section>
}
