import { lazy, Suspense, useState } from 'react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { AppRoot, Button, Spinner } from '@telegram-apps/telegram-ui'
import { ArrowLeft, Plus, ChevronRight, FilePenLine } from 'lucide-react'
import { api, loginHint, type Post } from './api'

import { Channel } from './Channel'

const Editor = lazy(() => import('./Editor'))

function Drafts({ open }: { open: (id: number | 'new') => void }) {
  const posts = useQuery({ queryKey: ['draft'], queryFn: () => api<Post[]>('/posts?status=draft') })
  return <>
    <header>
      <h1>Мои посты</h1>
      <Button before={<Plus size={18} />} onClick={() => open('new')}>Создать пост</Button>
    </header>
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
  const post = useQuery({ queryKey: ['post', id], refetchOnWindowFocus: false, queryFn: () => api<Post>('/posts/' + id) })
  if (post.data) return <Editor initial={post.data} back={back} />
  return <>
    <button onClick={back}><ArrowLeft />Мои посты</button>
    {post.isPending && <Spinner size="m" />}
    {post.error && <p role="alert">{post.error.message}</p>}
  </>
}

function Home({ open }: { open: (id: number | 'new') => void }) {
  const [channel, select] = useState(false)
  return <>
    <nav>
      <button aria-pressed={!channel} onClick={() => select(false)}>Мои посты</button>
      <button aria-pressed={channel} onClick={() => select(true)}>Мой канал</button>
    </nav>
    {channel ? <Channel /> : <Drafts open={open} />}
  </>
}

export function App() {
  const [client] = useState(() => new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, networkMode: 'always' },
      mutations: { retry: false, networkMode: 'always' },
    },
  }))
  const [id, open] = useState<number | 'new'>(() => Number(new URLSearchParams(location.search).get('post')))
  return <AppRoot>
    <QueryClientProvider client={client}>
      <main><Suspense fallback={<Spinner size="m" />}>
        {!window.Telegram?.WebApp.initData ? <p role="alert">{loginHint}</p>
          : id === 'new' ? <Editor back={() => open(0)} />
          : id ? <Draft id={id} back={() => open(0)} /> : <Home open={open} />}
      </Suspense></main>
    </QueryClientProvider>
  </AppRoot>
}
