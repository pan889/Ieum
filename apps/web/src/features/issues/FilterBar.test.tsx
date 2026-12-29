/**
 * 목록의 텍스트 필터를 **치는 동안**.
 *
 * 필터의 주인은 URL 이고, URL 은 앞뒤 공백을 떼며 한 박자 늦게 돌아온다.
 * 글자마다 그 왕복을 거치면 띄어쓰기가 사라지고 한글 조합이 끊긴다.
 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { FilterBar } from './FilterBar'
import { EMPTY_FILTERS, type IssueFilters } from './iql'
import { toFilters, toSearch } from './urlState'

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))
vi.mock('@/features/projects/ProjectPicker', () => ({ ProjectPicker: () => null }))
vi.mock('./IqlEditor', () => ({
  IqlEditor: ({ value }: { value: string }) => <p>{`iql:${value}`}</p>,
}))
vi.mock('./hooks', () => ({
  projectByKey: (key: string) => ['project', key],
  useIssueTypes: () => ({ data: [] }),
  useProjectByKey: () => ({ data: null }),
}))

const seen: IssueFilters[] = []

/** 화면이 하는 일을 그대로 한다: 필터를 주소로 접었다가 다시 편다. */
function Harness() {
  const [filters, setFilters] = useState(EMPTY_FILTERS)
  const [iql, setIql] = useState<string | null>(null)
  return (
    <QueryClientProvider client={new QueryClient()}>
      <FilterBar
        filters={filters}
        onFiltersChange={(next) => {
          seen.push(next)
          setFilters(toFilters(toSearch(next)))
        }}
        iqlDraft={iql}
        onIqlDraftChange={setIql}
        onRun={() => undefined}
      />
      <button type="button" onClick={() => { setFilters(EMPTY_FILTERS) }}>
        back
      </button>
    </QueryClientProvider>
  )
}

const box = () => screen.getByLabelText<HTMLInputElement>('issues:filter.text')
const type = (value: string) => { fireEvent.change(box(), { target: { value } }) }
const wait = (ms: number) => { act(() => { vi.advanceTimersByTime(ms) }) }

beforeEach(() => {
  vi.useFakeTimers()
  seen.length = 0
  render(<Harness />)
})
afterEach(() => { vi.useRealTimers() })

describe('FilterBar / 텍스트', () => {
  it('손을 멈춘 뒤에 한 번 거르고, 친 띄어쓰기는 칸에 남는다', () => {
    type('l')
    type('login')
    type('login ')
    expect(seen).toHaveLength(0)
    wait(1000)
    expect(seen).toHaveLength(1)
    expect(box().value).toBe('login ')

    type('login page')
    wait(1000)
    expect(seen.at(-1)?.text).toBe('login page')
  })

  it('조합 중에는 거르지 않는다', () => {
    fireEvent.compositionStart(box())
    type('버ㄱ')
    wait(5000)
    expect(seen).toHaveLength(0)
    type('버그')
    fireEvent.compositionEnd(box())
    wait(1000)
    expect(seen.map((f) => f.text)).toEqual(['버그'])
  })

  it('Enter 는 기다리지 않는다', () => {
    type('login')
    fireEvent.keyDown(box(), { key: 'Enter' })
    expect(seen.map((f) => f.text)).toEqual(['login'])
    wait(1000)
    expect(seen).toHaveLength(1)
  })

  it('치자마자 칩을 누르면 둘 다 남는다', () => {
    type('login')
    fireEvent.click(screen.getByRole('button', { name: 'issues:category.todo' }))
    wait(1000)
    expect(seen).toHaveLength(1)
    expect(seen[0]).toMatchObject({ text: 'login', statusCategories: ['todo'] })
  })

  it('주소가 밖에서 바뀌면 따라간다', () => {
    type('login')
    wait(1000)
    fireEvent.click(screen.getByRole('button', { name: 'back' }))
    expect(box().value).toBe('')
    wait(1000)
    expect(seen).toHaveLength(1)
  })

  it('치자마자 질의로 바꿔도 그 글자가 질의에 있다', () => {
    type('login')
    fireEvent.click(screen.getByRole('button', { name: 'issues:filter.toIql' }))
    expect(screen.getByText(/^iql:.*login/)).toBeInTheDocument()
  })
})
