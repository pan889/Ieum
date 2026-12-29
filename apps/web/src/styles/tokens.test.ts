import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'

/**
 * 글자와 바탕의 대비 4.5:1 (ux-principles 8절).
 *
 * 색을 눈으로 고르면 자기 화면에서만 읽히는 값이 들어간다. 두 테마의 짝을 다
 * 세어 둔다 — 토큰 하나를 옮기면 어느 짝이 무너지는지 여기서 바로 나온다.
 */

// vitest 는 `apps/web` 에서 돈다.
const css = readFileSync('src/styles/tokens.css', 'utf8')

type Rgb = readonly [number, number, number]

function palette(selector: string): Map<string, Rgb> {
  const start = css.indexOf(`${selector} {`)
  const block = css.slice(start, css.indexOf('\n  }', start))
  const found = new Map<string, Rgb>()
  for (const [, name, r, g, b] of block.matchAll(/--ieum-([a-z-]+): (\d+) (\d+) (\d+);/g)) {
    found.set(String(name), [Number(r), Number(g), Number(b)])
  }
  return found
}

function luminance(color: Rgb): number {
  const [r, g, b] = color.map((raw) => {
    const v = raw / 255
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4
  }) as [number, number, number]
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrast(a: Rgb, b: Rgb): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number]
  return (hi + 0.05) / (lo + 0.05)
}

const PLANES = ['bg', 'surface', 'surface-raised', 'sunken']
const PAIRS: [string, string][] = [
  ...['fg', 'muted', 'subtle', 'accent', 'danger', 'warning', 'success', 'progress'].flatMap(
    (text) => PLANES.map((plane): [string, string] => [text, plane]),
  ),
  ...['accent', 'danger', 'warning', 'success', 'progress'].map((tone): [string, string] => [
    tone,
    `${tone}-soft`,
  ]),
  ['fg', 'accent-soft'],
  ['muted', 'accent-soft'],
  ['accent-fg', 'accent'],
  ['danger-fg', 'danger'],
  ...['sidebar-fg', 'sidebar-muted'].flatMap((text) =>
    ['sidebar', 'sidebar-hover'].map((plane): [string, string] => [text, plane]),
  ),
  ['accent', 'sidebar-active'],
]

describe.each([
  ['밝은 화면', ':root'],
  ['어두운 화면', "[data-theme='dark']"],
])('%s', (_, selector) => {
  const colors = palette(selector)

  it.each(PAIRS)('%s 글자는 %s 위에서 4.5:1 이상이다', (text, plane) => {
    const front = colors.get(text)
    const back = colors.get(plane)
    if (!front || !back) throw new Error(`토큰이 없다: ${text} / ${plane}`)
    expect(contrast(front, back)).toBeGreaterThanOrEqual(4.5)
  })

  it('진행과 완료는 서로 다른 색이다', () => {
    expect(colors.get('progress')).not.toEqual(colors.get('success'))
    expect(colors.get('progress')).not.toEqual(colors.get('accent'))
  })
})
