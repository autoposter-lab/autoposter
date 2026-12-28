import { useMutation } from '@tanstack/react-query'
import { Button } from '@telegram-apps/telegram-ui'

import { api } from './api'

export type ArchiveState = {
  count: number
  export_limit: number
  importing: boolean
  saved: number | null
  skipped: number
  error: string | null
}

type Props = { state: ArchiveState, bound: boolean, refresh: () => Promise<unknown> }

async function inspectArchive(file: File, limit: number) {
  if (file.size > limit) throw new Error('Файл слишком большой. Выгрузите историю за более короткий период.')
  const invalid = 'Нужен result.json одного канала в формате JSON.'
  let data
  try {
    data = JSON.parse(await file.text())
  } catch {
    throw new Error(invalid)
  }
  if (!data || typeof data !== 'object') throw new Error(invalid)
  if ('chats' in data || 'personal_information' in data) {
    throw new Error('В этом файле история всего аккаунта. Выгрузите историю одного канала.')
  }
  if (!['private_channel', 'public_channel'].includes(data.type) || !Array.isArray(data.messages)
    || typeof data.name !== 'string' || !data.name.trim()) throw new Error(invalid)
  return { name: data.name, file }
}

export function Archive({ state, bound, refresh }: Props) {
  const inspect = useMutation({ mutationFn: (file: File) => inspectArchive(file, state.export_limit) })
  const selected = inspect.data
  const upload = useMutation({
    mutationFn: (file: File) => api('/archive', 'POST', file),
    onSuccess: async () => {
      inspect.reset()
      await refresh()
    },
  })
  const clear = useMutation({
    mutationFn: () => api('/archive', 'DELETE'),
    onSuccess: async () => {
      inspect.reset()
      upload.reset()
      await refresh()
    },
  })
  const error = inspect.error ?? upload.error ?? clear.error ?? state.error

  return <section>
    <h2>Архив канала</h2>
    <p>Постов в архиве · {state.count}</p>
    {state.importing ? <p role="status">Загружаем посты…</p> :
      state.saved != null && <p role="status">
        {state.saved ? 'Сохранено постов · ' + state.saved : 'В файле нет подходящих публикаций'}
        <br />Пропущено записей · {state.skipped}
      </p>}
    <details open={Boolean(error)}>
      <summary>Где взять result.json?</summary>
      <ol>
        <li>На компьютере откройте свой канал в Telegram Desktop.</li>
        <li>Нажмите «⋮» вверху справа и выберите «Экспорт истории канала».</li>
        <li>Выберите формат JSON и нажмите «Экспортировать». Фото и видео можно не скачивать.</li>
        <li>Откройте папку с выгрузкой и загрузите сюда только result.json. История всего аккаунта не нужна.</li>
      </ol>
    </details>
    {state.importing ? null : selected ? <>
      <strong>Канал «{selected.name}»</strong>
      {!bound && <p>Если в файле есть публикации, этот канал закрепится за вами.
        Сменить его можно только после удаления всех данных через /reset.</p>}
      <header>
        <Button disabled={upload.isPending} onClick={() => upload.mutate(selected.file)}>
          {bound ? 'Обновить архив' : 'Загрузить'}
        </Button>
        <button disabled={upload.isPending} onClick={() => { inspect.reset(); upload.reset() }}>Отмена</button>
      </header>
    </> : <label className="upload">
      Выбрать result.json
      <input type="file" accept=".json,application/json" aria-label="Выберите result.json"
      disabled={inspect.isPending || upload.isPending} onChange={event => {
        const file = event.target.files?.[0]
        if (file) inspect.mutate(file)
        event.target.value = ''
      }} />
    </label>}
    {inspect.isPending && <p role="status">Проверяем файл…</p>}
    {error && <p role="alert">{typeof error === 'string' ? error : error.message}</p>}
    {(state.count > 0 || state.importing) && <div>
      <button className="danger" disabled={clear.isPending || upload.isPending} onClick={() => {
        if (window.confirm('Удалить архив и данные для поиска? Канал, посты в Telegram и черновики сохранятся.')) clear.mutate()
      }}>Удалить архив</button>
    </div>}
  </section>
}
