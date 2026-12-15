import test from 'node:test'
import assert from 'node:assert/strict'
import { installDom } from './fakedom.js'
import { caretPoint, readField, richField, setMarkdown } from '../public/compose.js'

function composer(t) {
  const document = installDom()
  const getSelection = globalThis.getSelection
  let point, time = 0
  const changes = []
  const el = richField(document.createElement('div'), { changed: () => changes.push(el.value) })
  const select = (node, offset) => { point = { node, offset } }
  document.createRange = () => ({ setStart(node, offset) { this.point = { node, offset } }, collapse() {} })
  globalThis.getSelection = () => ({
    focusNode: point?.node, focusOffset: point?.offset, isCollapsed: true,
    removeAllRanges() {}, addRange(range) { point = range.point },
  })
  t.after(() => { globalThis.getSelection = getSelection })
  select(el, 0)

  function event(type, data) {
    let prevented = false
    el.fire(type, { ...data, preventDefault() { prevented = true } })
    return prevented
  }
  function type(text, { inputType = 'insertText', isComposing = false } = {}) {
    for (const data of text) {
      const input = { inputType, data, isComposing, timeStamp: (time += 10) }
      assert.equal(event('beforeinput', input), false)
      const node = point.node.nodeType === 3 ? point.node : point.node.appendChild(document.createTextNode(''))
      const at = point.offset
      node.nodeValue = node.nodeValue.slice(0, at) + data + node.nodeValue.slice(at)
      select(node, at + data.length)
      event('input', input)
    }
  }
  const press = (key, modifiers) => event('keydown', { key, ...modifiers })
  const undo = () => assert.equal(press('z', { ctrlKey: true }), true)
  const redo = () => assert.equal(press('Z', { metaKey: true, shiftKey: true }), true)
  const caret = () => readField(el, caretPoint(el)).caret
  return { el, changes, select, type, event, press, undo, redo, caret, pause: () => { time += 1000 } }
}

test('typing undoes in words, and a pause or a caret jump starts a new step', t => {
  const { el, changes, select, type, undo, redo, caret, pause } = composer(t)
  type('one two')
  undo()
  assert.equal(el.value, 'one ')
  assert.equal(caret(), 4)
  assert.equal(changes.at(-1), 'one ')
  redo()
  assert.equal(el.value, 'one two')
  type('!')
  pause()
  type('?')
  select(el.firstChild.firstChild, 1)
  type('X')
  undo()
  assert.equal(el.value, 'one two!?')
  assert.equal(caret(), 1)
  undo()
  assert.equal(el.value, 'one two!')
  redo()
  assert.equal(caret(), 9, 'redo restores the edit’s caret, not the subsequent cursor move')
  type('.')
  redo()
  assert.equal(el.value, 'one two!?.', 'a new edit drops the old redo branch')
})

test('Enter, Shift+Enter, handled Backspace and paste each restore their own caret', t => {
  const { el, select, event, press, undo, redo, caret } = composer(t)
  el.value = '- milk'
  select(el.firstChild.firstChild.firstChild, 4)
  assert.equal(press('Enter'), true)
  assert.equal(el.value, '- milk\n- ')
  undo()
  assert.equal(el.value, '- milk')
  assert.equal(caret(), 6)
  redo()
  assert.equal(caret(), 9)
  assert.equal(press('Backspace'), true)
  assert.equal(el.value, '- milk\n')
  undo()
  assert.equal(el.value, '- milk\n- ')
  assert.equal(caret(), 9)

  select(el.firstChild.firstChild.firstChild, 2)
  assert.equal(press('Enter', { shiftKey: true }), true)
  undo()
  assert.equal(el.value, '- milk\n- ')
  assert.equal(caret(), 4)
  assert.equal(event('paste', { clipboardData: { getData: () => 'X\r\nY' } }), true)
  assert.equal(el.value, '- miX\nYlk\n- ')
  assert.equal(caret(), 7)
  undo()
  assert.equal(el.value, '- milk\n- ')
  assert.equal(caret(), 4)
  redo()
  assert.equal(el.value, '- miX\nYlk\n- ')
  assert.equal(caret(), 7)
})

test('list, closed mark and painted mention triggers are independent undo steps', t => {
  const { el, type, undo, redo, caret, select } = composer(t)
  type('- ')
  assert.equal(el.firstChild.tag, 'ul')
  undo()
  assert.equal(el.value, '-')
  assert.equal(caret(), 1)
  redo()
  assert.equal(el.firstChild.tag, 'ul')
  assert.equal(caret(), 2)

  el.value = '**bold*'
  select(el.firstChild.firstChild, 7)
  type('*')
  assert.equal(el.firstChild.firstChild.tag, 'strong')
  undo()
  assert.equal(el.value, '**bold*')
  redo()
  assert.equal(caret(), 8, 'caret is after the closing mark')
  const bold = el.firstChild.firstChild.firstChild
  select(bold, 2)
  type('X')
  assert.equal(el.value, '**boXld**')
  undo()
  assert.equal(caret(), 4, 'caret is inside the restored bold text')

  el.value = '@'
  select(el.firstChild.firstChild, 1)
  type('s')
  assert.equal(el.firstChild.firstChild.className, 'mention')
  undo()
  assert.equal(el.value, '@')
  redo()
  select(el.firstChild.firstChild.firstChild, 2)
  setMarkdown(el, '@scout ', 7)
  undo()
  assert.equal(el.value, '@s')
  assert.equal(caret(), 2)
  redo()
  assert.equal(el.value, '@scout ')
  assert.equal(caret(), 7)
})

test('browser history input and IME preserve Persian text and its caret', t => {
  const { el, type, event, press, caret, changes, select } = composer(t)
  el.setAttribute('dir', 'rtl')
  type('سلام ')
  event('compositionstart')
  type('دنیا', { inputType: 'insertCompositionText', isComposing: true })
  assert.equal(press('z', { ctrlKey: true }), false, 'the IME owns in-flight edits')
  assert.equal(changes.at(-1), 'سلام ')
  event('compositionend')
  assert.equal(el.value, 'سلام دنیا')
  assert.equal(event('beforeinput', { inputType: 'historyUndo', cancelable: true }), true)
  assert.equal(el.value, 'سلام ')
  assert.equal(caret(), 5)
  assert.equal(event('beforeinput', { inputType: 'historyRedo', cancelable: true }), true)
  assert.equal(el.value, 'سلام دنیا')
  assert.equal(caret(), 9)

  assert.equal(event('beforeinput', { inputType: 'historyUndo', cancelable: false }), false)
  const node = el.firstChild.firstChild
  node.nodeValue = 'native undo used a stale DOM node'
  select(node, 2)
  event('input', { inputType: 'historyUndo' })
  assert.equal(el.value, 'سلام ')
  assert.equal(caret(), 5)
  assert.equal(el.getAttribute('dir'), 'rtl')
})

test('clearing an accepted draft discards both history branches', t => {
  const { el, type, select, event, undo, redo } = composer(t)
  type('send this!')
  undo()
  assert.equal(el.value, 'send ')
  el.value = ''
  undo()
  redo()
  assert.equal(el.value, '')
  assert.equal(event('beforeinput', { inputType: 'historyUndo', cancelable: true }), true)
  assert.equal(el.value, '')
  select(el, 0)
  type('new')
  undo()
  undo()
  assert.equal(el.value, '')
})

test('a dictated insert and its deferred caret placement are one edit', t => {
  const { el, select, undo, redo, caret } = composer(t)
  el.value = 'before after'
  select(el.firstChild.firstChild, 7)
  setMarkdown(el, 'before spoken after')
  setMarkdown(el, el.value, 14)
  undo()
  assert.equal(el.value, 'before after')
  assert.equal(caret(), 7)
  redo()
  assert.equal(el.value, 'before spoken after')
  assert.equal(caret(), 14)
})
