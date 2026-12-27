import type { Editor } from '@tiptap/react'
import { useEditorState } from '@tiptap/react'
import {
  Bold, Italic, Underline, Strikethrough, Link, List, ListOrdered, Code, SquareCode,
  Heading1, Heading2, Heading3, Undo2, Redo2,
} from 'lucide-react'

// Адаптация Toolbar и Button из Simple Editor. Панель не забирает выделение при касании.
export function Toolbar({ editor }: { editor: Editor }) {
  const commands = [
    { label: 'Жирный', icon: Bold, mark: 'bold' },
    { label: 'Курсив', icon: Italic, mark: 'italic' },
    { label: 'Подчёркнутый', icon: Underline, mark: 'underline' },
    { label: 'Зачёркнутый', icon: Strikethrough, mark: 'strike' },
    { label: 'Ссылка', icon: Link, mark: 'link', run: editLink },
    { label: 'Код', icon: Code, mark: 'code' },
    { label: 'Блок кода', icon: SquareCode, mark: 'codeBlock', run: () => editor.chain().focus().toggleCodeBlock().run() },
    { label: 'Список', icon: List, mark: 'bulletList', run: () => editor.chain().focus().toggleBulletList().run() },
    { label: 'Нумерация', icon: ListOrdered, mark: 'orderedList', run: () => editor.chain().focus().toggleOrderedList().run() },
    ...([1, 2, 3] as const).map(level => ({
      label: 'Заголовок ' + level,
      icon: [Heading1, Heading2, Heading3][level - 1],
      mark: 'heading',
      level,
      run: () => editor.chain().focus().toggleHeading({ level }).run(),
    })),
    { label: 'Отменить правку', icon: Undo2, mark: '', run: () => editor.chain().focus().undo().run() },
    { label: 'Повторить правку', icon: Redo2, mark: '', run: () => editor.chain().focus().redo().run() },
  ]
  const active = useEditorState({
    editor,
    selector: () => commands.map(command =>
      editor.isActive(command.mark, 'level' in command ? { level: command.level } : {})),
  })

  function editLink() {
    const href = window.prompt('Адрес ссылки. Очистите поле, чтобы убрать ссылку.', editor.getAttributes('link').href ?? 'https://')?.trim()
    if (href === undefined) return
    const chain = editor.chain().focus().extendMarkRange('link')
    if (!href) chain.unsetLink().run()
    else if (!/^https?:\/\//i.test(href) || !URL.canParse(href)) window.alert('Введите адрес с http:// или https://')
    else if (editor.state.selection.empty && !editor.isActive('link')) {
      chain.insertContent({ type: 'text', text: href, marks: [{ type: 'link', attrs: { href } }] }).run()
    } else chain.setLink({ href }).run()
  }

  return <div role="toolbar" aria-label="Оформление" className="tiptap-toolbar" data-variant="fixed"
    onMouseDown={event => event.preventDefault()}>
    {commands.map(({ label, icon: Icon, mark, run }, index) =>
      <button key={label} data-slot="tiptap-button" className="tiptap-button"
        aria-label={label} title={label} aria-pressed={mark ? active[index] : undefined}
        onClick={run ?? (() => editor.chain().focus().toggleMark(mark).run())}>
        <Icon />
      </button>)}
  </div>
}
