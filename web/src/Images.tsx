import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Node, NodeViewWrapper, ReactNodeViewRenderer, type NodeViewProps, type Editor } from '@tiptap/react'
import { ImagePlus } from 'lucide-react'
import { image, type Material } from './api'

function Picture({ id, alt }: { id: number, alt: string }) {
  const [url, setUrl] = useState('')
  const { data, error } = useQuery({ queryKey: ['image', id], queryFn: () => image(id), staleTime: Infinity })
  useEffect(() => {
    if (!data) return
    const src = URL.createObjectURL(data)
    setUrl(src)
    return () => URL.revokeObjectURL(src)
  }, [data])
  if (error) return <span role="alert">{error.message}</span>
  return url ? <img src={url} alt={alt} draggable={false} /> : <span>Загрузка…</span>
}

function Illustration({ node, getPos, editor, deleteNode }: NodeViewProps) {
  const [expanded, toggle] = useState(false)
  function move(up: boolean) {
    const pos = getPos()
    if (pos == null || !editor.isEditable) return
    const { doc, tr } = editor.state
    const end = pos + node.nodeSize
    const neighbor = up ? doc.resolve(pos).nodeBefore : doc.resolve(end).nodeAfter
    if (!neighbor) return
    const target = up ? pos - neighbor.nodeSize : pos + neighbor.nodeSize
    editor.view.dispatch(tr.delete(pos, end).insert(target, node))
  }

  return <NodeViewWrapper contentEditable={false}>
    <button className="picture" disabled={!editor.isEditable} onClick={() => toggle(!expanded)} aria-expanded={expanded}>
      <Picture id={node.attrs.attachmentId} alt="Иллюстрация" />
    </button>
    {expanded && editor.isEditable && <div className="quick">
      <button onClick={() => move(true)}>Выше</button>
      <button onClick={() => move(false)}>Ниже</button>
      <button className="danger" onClick={() => { if (editor.isEditable) deleteNode() }}>Убрать</button>
    </div>}
  </NodeViewWrapper>
}

export const AttachmentImage = Node.create({
  name: 'attachmentImage',
  group: 'block',
  atom: true,
  addAttributes: () => ({ attachmentId: { default: null, rendered: false } }),
  // Не принимаем идентификаторы из HTML при вставке из буфера обмена.
  renderHTML: () => ['span', '[Иллюстрация]'],
  addNodeView: () => ReactNodeViewRenderer(Illustration),
})

export function ImagePicker({ editor, files }: { editor: Editor, files: Material[] }) {
  const [open, toggle] = useState(false)
  const pictures = files.filter(file => file.image)
  function insert(id: number) {
    const { $from, to } = editor.state.selection
    const position = $from.depth ? $from.after(1) : to
    editor.commands.insertContentAt(position, { type: 'attachmentImage', attrs: { attachmentId: id } })
    toggle(false)
  }

  return <div>
    <button onClick={() => toggle(!open)} aria-expanded={open}><ImagePlus />Вставить изображение</button>
    {open && <section>
      {pictures.length === 0 && <p>Отправьте изображение в тему поста и откройте редактор заново.</p>}
      {pictures.map(file => <button key={file.id} className="thumbnail" onClick={() => insert(file.id)}>
        <Picture id={file.id} alt="" />{file.name}
      </button>)}
    </section>}
  </div>
}
