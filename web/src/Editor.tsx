import { useEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { EditorContent, useEditor } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'
import { Button } from '@telegram-apps/telegram-ui'
import { ArrowLeft } from 'lucide-react'
import { api, goToChat, ApiError, type Post } from './api'
import { AttachmentImage, ImagePicker } from './Images'
import { Toolbar } from './Toolbar'
import { DocumentPicker } from './DocumentPicker'

type Props = { initial?: Post, back: () => void }

export default function Editor({ initial, back }: Props) {
  const [post, setPost] = useState(initial)
  const [attachment, setAttachment] = useState(initial?.attachment_id ?? null)
  const [requestId] = useState(() => crypto.randomUUID())
  const uncertain = useRef<string>()
  const [dirty, setDirty] = useState(false)
  const locked = post?.status === 'scheduled'
  const editor = useEditor({
    content: initial?.document,
    editable: !locked,
    extensions: [
      AttachmentImage,
      StarterKit.configure({
        blockquote: false, horizontalRule: false, trailingNode: false,
        heading: { levels: [1, 2, 3] },
        link: { openOnClick: false, isAllowedUri: href => /^https?:\/\//i.test(href) },
      }),
    ],
    editorProps: { attributes: { role: 'textbox', 'aria-label': 'Текст поста' } },
    onUpdate: () => setDirty(true),
  })

  useEffect(() => {
    if (!dirty) return
    const app = window.Telegram?.WebApp
    app?.enableClosingConfirmation?.()
    return () => app?.disableClosingConfirmation?.()
  }, [dirty])

  const save = useMutation({
    mutationFn: async () => {
      if (!editor?.getText().trim()) throw new Error('Напишите текст поста.')
      const document = editor.getJSON()
      if (!post) uncertain.current ??= JSON.stringify(document)
      return post
        ? api<Post>('/posts/' + post.id, 'PUT', { version: post.version, document, attachment_id: attachment })
        : api<Post>('/posts', 'POST', { request_id: requestId, document })
    },
    onSuccess: saved => {
      setPost(saved)
      // После потери ответа сервер мог уже принять первый вариант текста.
      setDirty(!post && uncertain.current !== JSON.stringify(editor?.getJSON())
        && JSON.stringify(saved.document) !== JSON.stringify(editor?.getJSON()))
      uncertain.current = undefined
    },
    onError: error => {
      if (error instanceof ApiError && error.status) uncertain.current = undefined
    },
    onSettled: () => editor?.setEditable(true, false),
  })

  if (!editor) return null
  return <>
    <header>
      <button disabled={save.isPending} onClick={() => {
        if (!dirty || window.confirm('Выйти без сохранения? Правки будут потеряны.')) back()
      }}><ArrowLeft />Мои посты</button>
      {!locked && <Button disabled={!dirty || save.isPending} onClick={() => {
        editor.setEditable(false, false)
        save.mutate()
      }}>Сохранить</Button>}
    </header>
    <h1>Редактор</h1>
    {post && !dirty && <>
      <button onClick={() => goToChat(post.dialog_url)}>Открыть диалог</button>
      <p>Если переход не сработал, откройте у бота тему «{post.title}».</p>
    </>}
    {locked && <p>Чтобы изменить пост, сначала отмените публикацию.</p>}
    {save.isSuccess && !dirty && <p role="status">Пост сохранён</p>}
    {save.isSuccess && dirty && <p>Есть несохранённые изменения</p>}
    {save.error && <div role="alert">
      {save.error instanceof ApiError && save.error.status === 0 && 'Сохранение не подтверждено. '}
      {save.error.message}
      {save.error instanceof ApiError && save.error.status === 409 &&
        <p>Скопируйте свой текст, затем откройте пост заново.</p>}
    </div>}
    <section className="editor">
      {!locked && !save.isPending && <Toolbar editor={editor} />}
      <EditorContent editor={editor} />
    </section>
    {post && !locked && !save.isPending && <ImagePicker editor={editor} files={post.files} />}
    {post && <DocumentPicker files={post.files} selected={attachment} readOnly={locked || save.isPending}
      change={id => { setAttachment(id); setDirty(true) }} />}
    {post && <p>В канал попадут только вставленные изображения и выбранный документ. Вместе до 50 вложений.</p>}
    {!post && <p>Сначала сохраните черновик. Потом отправьте файлы в чат этого поста, и они появятся здесь</p>}
  </>
}
