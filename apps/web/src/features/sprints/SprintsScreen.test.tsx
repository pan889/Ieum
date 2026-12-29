import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

import type { Project } from '@ieum/api-client'

import { SprintsScreen } from './SprintsScreen'

const { sprintsApi, searchApi } = vi.hoisted(() => ({
  sprintsApi: { list: vi.fn(), assign: vi.fn(), burndown: vi.fn() },
  searchApi: { search: vi.fn() },
}))
vi.mock('@/shared/api', () => ({ sprintsApi, searchApi }))
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}))
vi.mock('@tanstack/react-router', () => ({ Link: () => null }))
vi.mock('@/features/projects/ProjectPicker', () => ({
  ProjectPicker: ({ onPick }: { onPick: (project: Project) => void }) =>
    ['A', 'B'].map((key) => (
      <button key={key} type="button" onClick={() => { onPick(project(key)) }}>
        {`project ${key}`}
      </button>
    )),
}))

const project = (key: string): Project => ({
  id: key,
  key,
  name: key,
} as unknown as Project)

beforeEach(() => {
  sprintsApi.list.mockImplementation((id: string) =>
    Promise.resolve([
      { id: `s-${id}`, name: `S ${id}`, goal: null, state: 'future', issues: 0, remaining_issues: 0, starts_at: null, ends_at: null },
    ]),
  )
  searchApi.search.mockImplementation(({ iql }: { iql: string }) => {
    const key = iql.includes('"B"') || iql.includes('= B') ? 'B-1' : 'A-1'
    return Promise.resolve({ items: [{ id: `id-${key}`, key, summary: 'x' }], next_cursor: null })
  })
  sprintsApi.assign.mockResolvedValue(undefined)
})

it('프로젝트를 바꾸면 앞 프로젝트에서 고른 이슈를 싣지 않는다', async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SprintsScreen />
    </QueryClientProvider>,
  )
  fireEvent.click(screen.getByRole('button', { name: 'project A' }))
  fireEvent.click(await screen.findByRole('checkbox', { name: 'A-1 x' }))

  fireEvent.click(screen.getByRole('button', { name: 'project B' }))
  fireEvent.click(await screen.findByRole('checkbox', { name: 'B-1 x' }))
  fireEvent.change(screen.getByLabelText('sprints:backlog.pickSprint'), { target: { value: 's-B' } })
  fireEvent.click(screen.getByRole('button', { name: 'sprints:backlog.add' }))

  await vi.waitFor(() => { expect(sprintsApi.assign).toHaveBeenCalled() })
  expect(sprintsApi.assign).toHaveBeenCalledWith({
    project_id: 'B',
    sprint_id: 's-B',
    issue_ids: ['id-B-1'],
  })
})
