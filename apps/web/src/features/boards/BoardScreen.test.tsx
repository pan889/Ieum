/** 보드에서 카드를 옮기는 대화상자와, 옮긴 뒤 다른 화면이 낡지 않는가. */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { BoardScreen } from './BoardScreen'

const { boardsApi, issuesApi } = vi.hoisted(() => ({
  boardsApi: { content: vi.fn(), move: vi.fn(), update: vi.fn() },
  issuesApi: { transitions: vi.fn() },
}))
vi.mock('@/shared/api', () => ({ boardsApi, issuesApi }))
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))
vi.mock('@tanstack/react-router', () => ({
  useParams: () => ({ boardId: 'b1' }),
  Link: ({ children }: { children: React.ReactNode }) => <a href="/boards">{children}</a>,
}))
vi.mock('@/features/issues/hooks', () => ({
  useUserNames: () => ({ data: new Map<string, string>() }),
  useWorkflowStates: () => ({ data: [] }),
}))

const card = {
  id: 'i1',
  key: 'ENG-1',
  summary: 'card',
  type_name: 'Task',
  priority: 3,
  labels: [],
  assignee_id: null,
  version: 1,
}

function show() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  })
  render(
    <QueryClientProvider client={client}>
      <BoardScreen />
    </QueryClientProvider>,
  )
  return client
}

beforeEach(() => {
  vi.clearAllMocks()
  boardsApi.content.mockResolvedValue({
    board: { id: 'b1', name: 'Board', project_id: 'p1', sprint_mode: 'all', swimlane_by: null },
    sprint: null,
    lanes: [
      {
        key: '',
        label: '',
        columns: [{ name: 'Todo', iql: '', issues: [card], loaded: 1, truncated: false, wip_limit: null, over_wip: false }],
      },
    ],
  })
  boardsApi.move.mockResolvedValue({})
  issuesApi.transitions.mockResolvedValue([
    { id: 't1', name: 'Start', to_state_id: 's2', to_state_name: 'Doing', blocked_by: [] },
  ])
})

describe('BoardScreen / 상태 변경 대화상자', () => {
  it('초점이 안으로 들어가고, Esc 로 닫으면 있던 자리로 돌아온다', async () => {
    show()
    const opener = await screen.findByRole('button', { name: 'issues:transition.title' })
    opener.focus()
    fireEvent.click(opener)
    const dialog = screen.getByRole('dialog')
    expect(dialog).toHaveFocus()

    fireEvent.keyDown(dialog, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(opener).toHaveFocus()
  })
})

describe('BoardScreen / 옮긴 뒤', () => {
  it('이슈 상세와 목록의 캐시도 낡은 것이 된다', async () => {
    // 상세가 옛 `version` 을 들고 있으면 거기서 이어 고칠 때 아무도 안 고쳤는데
    // 409 가 난다.
    const client = show()
    client.setQueryData(['issues', 'detail', 'ENG-1'], card)
    client.setQueryData(['sprints', 'list', 'p1'], [])
    fireEvent.click(await screen.findByRole('button', { name: 'issues:transition.title' }))
    fireEvent.click(await screen.findByRole('button', { name: /Start/ }))

    await waitFor(() => {
      expect(client.getQueryState(['issues', 'detail', 'ENG-1'])?.isInvalidated).toBe(true)
    })
    expect(client.getQueryState(['sprints', 'list', 'p1'])?.isInvalidated).toBe(true)
    expect(boardsApi.content).toHaveBeenCalledTimes(2)
  })
})
