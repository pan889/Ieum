import { describe, expect, it } from 'vitest'

import { caretPosition } from './Wysiwyg'

/** 편집기 상자는 화면 왼쪽 위에서 (300, 500) 떨어져 있고 폭이 600 이다. */
const box = new DOMRect(300, 500, 600, 200)

describe('caretPosition', () => {
  it('편집기 상자를 기준으로 캐럿 바로 아래에 놓는다', () => {
    expect(caretPosition(new DOMRect(340, 520, 1, 20), box, 256)).toEqual({ left: 40, top: 44 })
  })

  it('오른쪽 끝에서는 상자 안으로 당긴다', () => {
    expect(caretPosition(new DOMRect(880, 520, 1, 20), box, 256).left).toBe(600 - 256)
  })

  it('상자가 목록보다 좁아도 왼쪽으로 넘치지 않는다', () => {
    const narrow = new DOMRect(0, 0, 200, 100)
    expect(caretPosition(new DOMRect(150, 0, 1, 20), narrow, 256).left).toBe(0)
  })
})
