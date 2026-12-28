import { useState } from 'react'
import { Paperclip } from 'lucide-react'
import type { Material } from './api'

type Props = {
  files: Material[]
  selected: number | null
  readOnly: boolean
  change: (id: number | null) => void
}

export function DocumentPicker({ files, selected, readOnly, change }: Props) {
  const [open, toggle] = useState(false)
  const documents = files.filter(file => !file.image)
  const current = documents.find(file => file.id === selected)
  function choose(id: number | null) {
    toggle(false)
    change(id)
  }

  return <>
    {selected != null && <div>
      <strong>{current?.name ?? 'Документ недоступен'}</strong>
      {!readOnly && <button className="danger" onClick={() => choose(null)}>Убрать документ</button>}
    </div>}
    {!readOnly && <>
      <button onClick={() => toggle(!open)} aria-expanded={open}>
        <Paperclip />{selected == null ? 'Прикрепить документ' : 'Заменить документ'}
      </button>
      {open && <section>
        {documents.length === 0 && <p>Отправьте документ в тему поста и откройте редактор заново.</p>}
        {documents.map(file => <div key={file.id}>
          <button disabled={selected === file.id} onClick={() => choose(file.id)}>{file.name}</button>
        </div>)}
      </section>}
    </>}
  </>
}
