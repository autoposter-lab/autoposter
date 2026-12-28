import { useMutation, useQuery } from '@tanstack/react-query'
import { Button, Spinner } from '@telegram-apps/telegram-ui'
import { CalendarClock, ChevronRight, FilePenLine, MessageCircle, Plus, Send } from 'lucide-react'
import { api, goToChat, type PostSummary } from './api'

const filters = {
  draft: 'Черновики',
  scheduled: 'Запланированные',
  published: 'Опубликованные',
}

const empty = {
  draft: 'Черновиков пока нет',
  scheduled: 'Нет запланированных публикаций',
  published: 'Нет опубликованных постов',
}

type Props = {
  status: PostSummary['status']
  select: (status: PostSummary['status']) => void
  open: (id: number | 'new') => void
}

export function Posts({ status, select, open }: Props) {
  const posts = useQuery({ queryKey: ['posts', status], queryFn: () => api<PostSummary[]>('/posts?status=' + status) })
  const cancel = useMutation({
    mutationFn: (id: number) => api('/releases/' + id + '/cancel', 'POST'),
    onSuccess: () => posts.refetch(),
  })
  const preview = useMutation({
    mutationFn: (id: number) => api<{dialog_url: string}>('/posts/' + id + '/preview', 'POST'),
  })

  return <>
    <Button stretched disabled={!posts.data || Boolean(posts.error)}
      before={<Plus size={18} />} onClick={() => open('new')}>Создать пост</Button>
    <div className="filters">
      {(Object.keys(filters) as PostSummary['status'][]).map(key =>
        <button key={key} aria-pressed={status === key} onClick={() => select(key)}>{filters[key]}</button>)}
    </div>
    {posts.isPending && <Spinner size="m" />}
    {posts.error && <p role="alert">{posts.error.message}</p>}
    {status === 'scheduled' && cancel.error && <p role="alert">{cancel.error.message}</p>}
    {status === 'scheduled' && cancel.isSuccess && <p role="status">Публикация отменена</p>}
    {status === 'published' && preview.error && <p role="alert">{preview.error.message}</p>}
    {!posts.error && posts.data?.length === 0 && <section className="empty">
      <FilePenLine size={40} />
      <h2>{empty[status]}</h2>
      <p>Напишите свой пост или обсудите идею в чате с ботом.</p>
    </section>}
    {!posts.error && posts.data?.map(post => <section key={post.id}>
      <button className="post" onClick={() => open(post.id)}>
        {post.title}<ChevronRight />
      </button>
      {status === 'draft' &&
        <button onClick={() => goToChat(post.dialog_url)}><MessageCircle />Открыть диалог</button>}
      {status === 'published' && <button disabled={preview.isPending} onClick={() => preview.mutate(post.id, {
        // После ухода из списка ответ не должен закрыть другое окно Mini App.
        onSuccess: result => goToChat(result.dialog_url),
      })}>
        <Send />Опубликовать снова
      </button>}
      {status === 'scheduled' && <>
        <p><CalendarClock size={16} /> {post.scheduled_at?.replace('T', ' ')} · {post.timezone}</p>
        {post.release_id && <button className="danger" disabled={cancel.isPending} onClick={() => {
          if (post.release_id && window.confirm('Отменить публикацию?')) cancel.mutate(post.release_id)
        }}>Отменить публикацию</button>}
      </>}
    </section>)}
  </>
}
