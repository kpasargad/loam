// The app document starts this small module before the main module graph.
// Only a plain Chats landing needs the speculative request.
import { authenticatedFetch } from './auth.js'

const list = '/threads?archived=1'
const address = globalThis.location
let initial = address?.pathname === '/' && !address.search && !address.hash
  ? authenticatedFetch(`/api${list}`).catch(() => null)
  : null

export function takeInitialChatList(path) {
  if (path !== list) return null
  const response = initial
  initial = null
  return response
}
