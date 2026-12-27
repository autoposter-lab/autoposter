import { useEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { EditorContent, useEditor } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'
import { Button } from '@telegram-apps/telegram-ui'
import { ArrowLeft } from 'lucide-react'
import { api, goToChat, ApiError, editorAccount, sameContent, saveEdit, type Post } from './api'
import { AttachmentImage, ImagePicker } from './Images'
import { Toolbar } from './Toolbar'
import { DocumentPicker } from './DocumentPicker'
import { Backup, Restore } from './Recovery'

type Props = { initial?: Post, back: () => void }

export default function Editor({ initial, back }: Props) {
  const [post, setPost] = useState(initial)
  const [attachment, setAttachment] = useState(initial?.attachment_id ?? null)
  const [requestId, setRequestId] = useState<string>(() => crypto.randomUUID())
  const [account] = useState(editorAccount)
  const storageKey = account && `post:${account}:${post?.id ?? 'new'}`
  const restored = useRef<string>()
  const [dirty, setDirty] = useState(false)
  const locked = post?.locked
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

  const preview = useMutation({
    mutationFn: (draft: Post) => api<{dialog_url: string}>(
      '/posts/' + draft.id + '/preview?version=' + draft.version, 'POST'),
    onSuccess: result => goToChat(result.dialog_url),
    onSettled: () => editor?.setEditable(true, false),
  })

  const save = useMutation({
    mutationFn: async () => {
      if (!editor?.getText().trim()) throw new Error('Напишите текст поста.')
      const document = editor.getJSON()
      return post
        ? saveEdit(post, document, attachment)
        : api<Post>('/posts', 'POST', { request_id: requestId, document })
    },
    onSuccess: saved => {
      setPost(saved)
      // После потери ответа сервер мог уже принять первый вариант текста.
      const changed = !post && editor && !sameContent(saved, editor.getJSON(), attachment)
      setDirty(Boolean(changed))
      if (restored.current && !changed) {
        try {
          localStorage.removeItem(restored.current)
        } catch {
          // Сервер уже подтвердил сохранение, даже если локальное хранилище недоступно.
        }
        restored.current = undefined
      }
    },
    onSettled: saved => editor?.setEditable(!saved?.locked, false),
  })

  const pending = save.isPending || preview.isPending
  if (!editor) return null
  return <>
    <header>
      <button disabled={pending} onClick={() => {
        if (!dirty || window.confirm('Выйти без сохранения? Правки будут потеряны.')) back()
      }}><ArrowLeft />Мои посты</button>
      {!locked && <Button disabled={!dirty || save.isPending} onClick={() => {
        editor.setEditable(false, false)
        preview.reset()
        save.mutate()
      }}>Сохранить</Button>}
    </header>
    <h1>Редактор</h1>
    {storageKey && !dirty && !locked && !pending &&
      <Restore storageKey={storageKey} editor={editor} version={post?.version ?? 0}
        restore={copy => {
          editor.commands.setContent(copy.document)
          setAttachment(copy.attachment)
          setRequestId(copy.requestId)
          restored.current = storageKey
          setDirty(true)
        }} />}
    {post && !dirty && <>
      {post.status === 'draft' && !locked && <button disabled={pending} onClick={() => {
        editor.setEditable(false, false)
        preview.mutate(post)
      }}>Предпросмотр в чате</button>}
      {preview.error && <p role="alert">{preview.error.message}</p>}
      <button onClick={() => goToChat(post.dialog_url)}>Открыть диалог</button>
      <p>Если переход не сработал, откройте у бота тему «{post.topic}».</p>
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
    {save.error instanceof ApiError && save.error.status === 401 &&
      <Backup storageKey={storageKey} existing={!!post} copy={() => ({
        document: editor.getJSON(), attachment, version: post?.version ?? 0, requestId,
      })} />}
    <section className="editor">
      {!locked && !pending && <Toolbar editor={editor} />}
      <EditorContent editor={editor} />
    </section>
    {post && !locked && !pending && <ImagePicker editor={editor} files={post.files} />}
    {post && <DocumentPicker files={post.files} selected={attachment} readOnly={locked || pending}
      change={id => { setAttachment(id); setDirty(true) }} />}
    {post && <p>В канал попадут только вставленные изображения и выбранный документ. Вместе до 50 вложений.</p>}
    {!post && <p>Сначала сохраните черновик. Потом отправьте файлы в чат этого поста, и они появятся здесь</p>}
  </>
}
