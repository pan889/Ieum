/** 자동 저장된 초안을 닫았다 다시 열 때. */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

import type { PageDraft, WikiPage } from '@ieum/api-client'

import { PageDetail } from './PageDetail'

const { pages } = vi.hoisted(() => ({
  pages: { draft: { get: vi.fn(), save: vi.fn(), discard: vi.fn() } },
}))
vi.mock('@/shared/api', () => ({ wikiApi: { pages } }))
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))
vi.mock('@tanstack/react-router', () => ({ Link: () => null }))
vi.mock('@/features/notifications/WatchButton', () => ({ WatchButton: () => null }))
vi.mock('@/features/issues/hooks', () => ({ useUserNames: () => ({ data: new Map() }) }))
vi.mock('./Comments', () => ({ Comments: () => null }))
vi.mock('./TaskPanel', () => ({ TaskPanel: () => null }))
// 소켓이 안 붙는 환경이다. 그때는 개인 초안이 글을 지킨다.
vi.mock('./useCollab', () => ({
  useCollab: () => ({ status: 'offline', peers: [], text: null, write: vi.fn(), bindSource: vi.fn() }),
}))
vi.mock('@/shared/markdown/RichText', () => ({
  RichText: () => null,
  DocumentPlaceProvider: () => null,
}))
vi.mock('@/shared/markdown/MarkdownEditor', () => ({
  MarkdownEditor: ({ value, onChange }: { value: string; onChange: (next: string) => void }) => (
    <textarea aria-label="body" value={value} onChange={(e) => { onChange(e.target.value) }} />
  ),
}))

const page = {
  id: 'p1',
  title: 'T',
  body: '게시본',
  slug: 's',
  path: 's',
  labels: [],
  status: 'published',
  version: 1,
  version_number: 1,
  parent_id: null,
  archived_at: null,
  updated_at: '2026-01-01T00:00:00Z',
} as unknown as WikiPage

let stored: PageDraft | null = null

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  stored = null
  pages.draft.get.mockImplementation(() => Promise.resolve(stored))
  pages.draft.save.mockImplementation((_id: string, body: Omit<PageDraft, 'updated_at'>) => {
    stored = { ...body, updated_at: '2026-01-02T00:00:00Z' }
    return Promise.resolve(stored)
  })
})

it('방금 자동 저장된 글로 다시 열린다', async () => {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PageDetail page={page} allNodes={[]} spaceKey="S" onChanged={() => undefined} />
    </QueryClientProvider>,
  )
  fireEvent.click(screen.getByRole('button', { name: 'wiki:page.edit' }))
  fireEvent.change(await screen.findByLabelText('body'), { target: { value: '한 시간 쓴 글' } })
  await act(async () => { await vi.advanceTimersByTimeAsync(2500) })
  expect(stored).toMatchObject({ body: '한 시간 쓴 글' })
  // 치는 동안에는 "되살렸다" 고 말하지 않는다.
  expect(screen.queryByText('wiki:draft.restored')).toBeNull()

  fireEvent.click(screen.getAllByRole('button', { name: 'common:action.cancel' })[0] as HTMLElement)
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  fireEvent.click(screen.getByRole('button', { name: 'wiki:page.edit' }))

  expect(await screen.findByLabelText('body')).toHaveValue('한 시간 쓴 글')
  vi.useRealTimers()
})
