/**
 * 고르면 저장되는 날짜 칸.
 *
 * `type="date"` 의 토막 입력은 브라우저만 한다(`e2e/typing.spec.ts`).
 * 여기서는 브라우저가 내는 이벤트를 그대로 흉내 내어 **언제 저장하는가**만 본다.
 */

import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { DateField } from './DateField'

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))

const onCommit = vi.fn()
beforeEach(() => { onCommit.mockReset() })

const box = () => screen.getByLabelText<HTMLInputElement>('due')
const type = (value: string) => {
  fireEvent.keyDown(box(), { key: '2' })
  fireEvent.change(box(), { target: { value } })
}

describe('DateField', () => {
  it('연도를 치는 동안에는 저장하지 않고, 칸을 떠날 때 한 번 저장한다', () => {
    render(<DateField label="due" value={null} onCommit={onCommit} />)
    for (const value of ['0002-12-31', '0020-12-31', '0202-12-31', '2026-12-31']) type(value)
    expect(onCommit).not.toHaveBeenCalled()
    expect(box().value).toBe('2026-12-31')

    fireEvent.blur(box())
    expect(onCommit.mock.calls).toEqual([['2026-12-31']])
  })

  it('Enter 로도 저장하고, 떠날 때 또 저장하지 않는다', () => {
    render(<DateField label="due" value={null} onCommit={onCommit} />)
    type('2026-12-31')
    fireEvent.keyDown(box(), { key: 'Enter' })
    fireEvent.blur(box())
    expect(onCommit).toHaveBeenCalledTimes(1)
  })

  it('달력에서 고른 날짜는 바로 저장한다', () => {
    render(<DateField label="due" value="2026-01-01" onCommit={onCommit} />)
    fireEvent.change(box(), { target: { value: '2026-12-31' } })
    expect(onCommit.mock.calls).toEqual([['2026-12-31']])
  })

  it('비우면 지우라고 보낸다', () => {
    render(<DateField label="due" value="2026-01-01" onCommit={onCommit} />)
    fireEvent.change(box(), { target: { value: '' } })
    expect(onCommit.mock.calls).toEqual([[null]])
  })

  it('덜 친 연도로 떠나면 저장하지 않고 그렇다고 말한다', () => {
    render(<DateField label="due" value="2026-01-01" onCommit={onCommit} />)
    type('0020-12-31')
    fireEvent.blur(box())
    expect(onCommit).not.toHaveBeenCalled()
    expect(screen.getByRole('alert')).toHaveTextContent('common:date.unfinished')
  })

  it('몇 토막만 지운 칸을 "지워라" 로 읽지 않는다', () => {
    render(<DateField label="due" value="2026-01-01" onCommit={onCommit} />)
    type('')
    // 토막이 남아 있으면 브라우저는 값은 비우고 `badInput` 을 세운다.
    Object.defineProperty(box(), 'validity', { value: { badInput: true } })
    fireEvent.blur(box())
    expect(onCommit).not.toHaveBeenCalled()
  })
})
