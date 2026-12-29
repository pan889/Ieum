/**
 * 손을 안 대고 읽기만 하는 사람이 **상대 화면에 남아 있는가.**
 *
 * 상대는 30초 동안 소식이 없으면 나간 사람으로 친다. 그래서 15초마다 살아 있다고
 * 말해야 하는데, 그 갱신을 보내지 않아 함께 읽던 사람이 서로에게서 사라졌다.
 *
 * `collab` 은 **가짜 시계를 세운 뒤에** 부른다. `lib0` 이 import 되는 순간의
 * `Date.now` 를 붙잡아 두므로, 위에서 부르면 시간이 흐르지 않아 고장이 안 보인다.
 */

import { afterEach, beforeEach, expect, it, vi } from 'vitest'

/** 프레즌스(1)를 다른 사람에게 그대로 중계하는 서버. */
class RelaySocket {
  static readonly OPEN = 1
  static all: RelaySocket[] = []
  readyState = 0
  binaryType = ''
  onopen: (() => void) | null = null
  onmessage: ((event: { data: ArrayBuffer }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null

  constructor() {
    RelaySocket.all.push(this)
  }

  send(message: Uint8Array) {
    if (message[0] !== 1) return
    for (const other of RelaySocket.all) {
      if (other !== this && other.readyState === RelaySocket.OPEN) {
        other.onmessage?.({ data: new Uint8Array(message).buffer })
      }
    }
  }

  close() {
    this.readyState = 3
    this.onclose?.()
  }
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('WebSocket', RelaySocket)
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('가만히 있어도 남아 있고, 나가면 바로 사라진다', async () => {
  const { CollabSession } = await import('./collab')
  const open = (userId: string) => {
    const session = new CollabSession(
      () => Promise.resolve({ url: '/collab/1' }),
      { userId, name: userId },
      { onText: vi.fn(), onSynced: vi.fn(), onPeers: vi.fn(), onStatus: vi.fn() },
    )
    session.connect()
    return session
  }
  const reader = open('reader')
  const idle = open('idle')
  await vi.advanceTimersByTimeAsync(0)
  for (const socket of RelaySocket.all) socket.readyState = RelaySocket.OPEN
  for (const socket of RelaySocket.all) socket.onopen?.()
  const names = () => reader.peers().map((peer) => peer.name)
  expect(names()).toEqual(['idle'])

  await vi.advanceTimersByTimeAsync(90_000)
  expect(names()).toEqual(['idle'])

  idle.close()
  expect(names()).toEqual([])
  reader.close()
})
