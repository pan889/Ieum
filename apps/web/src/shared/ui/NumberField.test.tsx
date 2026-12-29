import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { NumberField, parseNumber } from './NumberField'

describe('parseNumber', () => {
  it('0 은 값이고 빈 칸은 비움이다', () => {
    expect(parseNumber('0')).toBe(0)
    expect(parseNumber('')).toBeNull()
    expect(parseNumber('  ')).toBeNull()
  })

  it('못 읽는 글자는 비움으로 본다', () => {
    expect(parseNumber('abc')).toBeNull()
    expect(parseNumber('1e999')).toBeNull()
  })
})

describe('NumberField', () => {
  it('밖에서 값이 바뀌면 치던 글자 대신 그 값을 보인다', () => {
    const view = render(<NumberField label="n" value={null} onChange={() => undefined} />)
    const box = screen.getByLabelText<HTMLInputElement>('n')
    fireEvent.change(box, { target: { value: '1.50' } })
    view.rerender(<NumberField label="n" value={1.5} onChange={() => undefined} />)
    expect(box.value).toBe('1.50')
    view.rerender(<NumberField label="n" value={7} onChange={() => undefined} />)
    expect(box.value).toBe('7')
    view.rerender(<NumberField label="n" value={null} onChange={() => undefined} />)
    expect(box.value).toBe('')
  })

  it('소수를 브라우저가 막지 않는다', () => {
    render(<NumberField label="n" value={1.5} onChange={() => undefined} />)
    expect(screen.getByLabelText<HTMLInputElement>('n').checkValidity()).toBe(true)
  })
})
