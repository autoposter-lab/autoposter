import { useState } from 'react'
import type { Editor, JSONContent } from '@tiptap/core'

type Copy = {
  document: JSONContent
  attachment: number | null
  version: number
  requestId: string
}

type Props = {
  storageKey: string
  editor: Editor
  version: number
  restore: (copy: Copy) => void
}

export function Restore({ storageKey, editor, version, restore }: Props) {
  const [error, showError] = useState('')
  const [copy, setCopy] = useState<Copy | null>(() => {
    try {
      const data = JSON.parse(localStorage.getItem(storageKey) ?? 'null')
      if (data?.document?.type !== 'doc' || typeof data.requestId !== 'string') return null
      editor.schema.nodeFromJSON(data.document).check()
      return data
    } catch {
      return null
    }
  })
  if (!copy) return null
  const doc = editor.schema.nodeFromJSON(copy.document)
  return <section>
    <p>На этом устройстве есть несохранённая копия.</p>
    {copy.version === version
      ? <button onClick={() => restore(copy)}>Восстановить правки</button>
      : <>
        <p>Пост уже изменился. Скопируйте нужные фрагменты из старой копии.</p>
        <textarea readOnly aria-label="Текст старой копии"
          value={doc.textBetween(0, doc.content.size, '\n', '\n')} />
      </>}
    <button className="danger" onClick={() => {
      try {
        localStorage.removeItem(storageKey)
        setCopy(null)
      } catch {
        showError('Не удалось удалить копию. Очистите данные сайта на этом устройстве.')
      }
    }}>Удалить копию</button>
    {error && <p role="alert">{error}</p>}
  </section>
}

export function Backup({ storageKey, copy, existing }: {
  storageKey: string | null, copy: () => Copy, existing: boolean
}) {
  const [message, show] = useState('')
  function save() {
    try {
      if (!storageKey) throw new Error()
      if (localStorage.getItem(storageKey) && !window.confirm('Заменить предыдущую копию на устройстве?')) return
      localStorage.setItem(storageKey, JSON.stringify(copy()))
      show('Копия сохранена. Откройте приложение заново, ' +
        (existing ? 'выберите тот же пост' : 'нажмите «Создать пост»') + ' и восстановите правки.')
    } catch {
      show('Не удалось записать копию. Скопируйте текст вручную перед выходом.')
    }
  }
  return <section>
    <p>Перед выходом скопируйте текст или сохраните правки на личном устройстве. Копия хранится без шифрования.</p>
    <button onClick={save}>Сохранить копию на устройстве</button>
    {message && <p role="status">{message}</p>}
  </section>
}
