// Tab in an empty field whose placeholder is "예: …" fills in that example (like code completion).
// The cursor stays in the field; the next Tab moves on as usual.
const EXAMPLE = /^예\s*:\s*(.+)$/

export function fillExampleOnTab(event) {
  const el = event.target
  if (event.key !== 'Tab' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return
  if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) || el.readOnly || el.disabled || el.value) return
  if (el instanceof HTMLInputElement && !['text', 'search', 'email', 'url', 'tel', ''].includes(el.type)) return
  const example = EXAMPLE.exec(el.placeholder || '')?.[1]?.trim()
  if (!example) return
  event.preventDefault()
  // Use the native setter so React's controlled input sees the change.
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value').set.call(el, example.slice(0, el.maxLength > 0 ? el.maxLength : undefined))
  el.dispatchEvent(new Event('input', {bubbles: true}))
}
