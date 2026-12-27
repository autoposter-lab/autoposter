import { useState } from 'react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { AppRoot, Spinner } from '@telegram-apps/telegram-ui'
import { ArrowLeft, ChevronRight, FilePenLine } from 'lucide-react'
import { api, loginHint, type Post } from './api'

function Drafts({ open }: { open: (id: number) => void }) {
  const posts = useQuery({ queryKey: ['draft'], queryFn: () => api<Post[]>('/posts?status=draft') })
  return <>
    <h1>Мои посты</h1>
    <h2>Черновики</h2>
    {posts.isPending && <Spinner size="m" />}
    {posts.error && <p role="alert">{posts.error.message}</p>}
    {posts.data?.length === 0 && <section className="empty">
      <FilePenLine size={40} />
      <h2>Черновиков пока нет</h2>
      <p>Напишите свой пост или обсудите идею в чате с ботом.</p>
    </section>}
    {posts.data?.map(post => <section key={post.id}>
      <button className="post" onClick={() => open(post.id)}>
        {post.title}<ChevronRight />
      </button>
    </section>)}
  </>
}

function Draft({ id, back }: { id: number, back: () => void }) {
  const post = useQuery({ queryKey: ['post', id], queryFn: () => api<Post>('/posts/' + id) })
  return <>
    <button onClick={back}><ArrowLeft />Мои посты</button>
    {post.isPending && <Spinner size="m" />}
    {post.error && <p role="alert">{post.error.message}</p>}
    {post.data && <section>{post.data.title}</section>}
  </>
}

export function App() {
  const [client] = useState(() => new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, networkMode: 'always' },
      mutations: { retry: false, networkMode: 'always' },
    },
  }))
  const [id, open] = useState(() => Number(new URLSearchParams(location.search).get('post')))
  return <AppRoot>
    <QueryClientProvider client={client}>
      <main>
        {!window.Telegram?.WebApp.initData ? <p role="alert">{loginHint}</p>
          : id ? <Draft id={id} back={() => open(0)} /> : <Drafts open={open} />}
      </main>
    </QueryClientProvider>
  </AppRoot>
}
