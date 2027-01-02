import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AddDataSourceModal } from '@/components/AddDataSourceModal'
import { SettingsModal } from '@/components/SettingsModal'
import { SetupWizard } from '@/components/SetupWizard'

type KeyEvent = { key: string; preventDefault: () => void; stopPropagation: () => void }

type Props = {
  id?: string
  type?: string
  htmlFor?: string
  role?: string
  children?: unknown
  disabled?: boolean
  'aria-disabled'?: boolean
  'aria-pressed'?: boolean
  onClick?: () => void
  onChange?: (event: { target: { value: string } }) => void
  onSubmit?: (event: { preventDefault: () => void }) => Promise<void>
  ref?: (dialog: unknown) => void
  onKeyDownCapture?: (event: KeyEvent) => void
  onKeyDown?: (event: KeyEvent) => void
  onClose?: (event: { currentTarget: unknown }) => void
  onFocus?: (event: { target: unknown }) => void
  onCancel?: (event: { cancelable: boolean; target: unknown; currentTarget: unknown; preventDefault: () => void }) => void
}

const { slots, cursor, elements, effects, dialog } = vi.hoisted(() => ({
  slots: [] as unknown[],
  cursor: { index: 0 },
  elements: [] as { type: unknown; props: unknown }[],
  effects: [] as (() => void | (() => void))[],
  dialog: { showModal: vi.fn(), close: vi.fn(), focus: vi.fn(), contains: vi.fn() },
}))

vi.mock('@/lib/logger', () => ({ logger: { info: vi.fn(), error: vi.fn() } }))

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = cursor.index++
    if (index === slots.length) slots.push(initial)
    return [slots[index], (next: unknown) => {
      slots[index] = typeof next === 'function' ? next(slots[index]) : next
    }]
  },
  useEffect: (effect: () => void | (() => void)) => { effects.push(effect) },
}))

vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const runtime = await importOriginal<typeof import('react/jsx-dev-runtime')>()
  return {
    ...runtime,
    jsxDEV: (...args: Parameters<typeof runtime.jsxDEV>) => {
      elements.push({ type: args[0], props: args[1] })
      return runtime.jsxDEV(...args)
    },
  }
})

function render(node: JSX.Element) {
  cursor.index = 0
  elements.length = 0
  effects.length = 0
  return renderToStaticMarkup(node)
}

const find = (type: string) => elements.filter((e) => e.type === type).map((e) => e.props as Props)

// Puts the window on the page, as React does, and returns what takes it away.
function open() {
  const { ref } = find('dialog')[0]
  ref!(dialog)
  return () => ref!(null)
}

// Presses a key in the window, on a control that does not use it.
function press(key: string) {
  const event = { key, preventDefault: vi.fn(), stopPropagation: vi.fn() }
  const { onKeyDownCapture, onKeyDown } = find('dialog')[0]
  onKeyDownCapture!(event)
  onKeyDown!(event)
  return event
}

function addDataSource(onConnect = vi.fn(), onClose: () => void = () => {}) {
  return (
    <AddDataSourceModal
      onClose={onClose}
      onConnect={onConnect}
      onSwitchSource={vi.fn()}
      onUpload={vi.fn()}
      onFixUpload={vi.fn()}
      onConfirm={vi.fn()}
      onRenameColumn={vi.fn()}
      onDropColumn={vi.fn()}
      onDiscard={vi.fn()}
    />
  )
}

const settings = (onClose = () => {}) => <SettingsModal current={null} onSave={vi.fn()} onClose={onClose} />

// Renders the add window on its PostgreSQL tab.
function remoteForm(onConnect = vi.fn()) {
  render(addDataSource(onConnect))
  find('button').find((props) => Array.isArray(props.children) && props.children[1] === 'PostgreSQL')!.onClick!()
  // The test keeps state by position, so the form must not inherit that of the tab it replaces.
  slots.length = 2
  return () => render(addDataSource(onConnect))
}

const type = (id: string, value: string) => find('input').find((props) => props.id === id)!.onChange!({ target: { value } })

const submit = () => find('form')[0].onSubmit!({ preventDefault: vi.fn() })

// Each field has an id, and one label that points to it.
function expectLabelled(ids: string[]) {
  expect(find('input').map((props) => props.id)).toEqual(ids)
  expect(find('label').map((props) => props.htmlFor)).toEqual(ids)
}

beforeEach(() => {
  slots.length = 0
  vi.clearAllMocks()
  // The settings and the wizard ask the server on opening; no answer unless a test gives one.
  vi.stubGlobal('fetch', () => new Promise(() => {}))
  vi.stubGlobal('MutationObserver', class { observe() {} disconnect() {} })
  vi.stubGlobal('document', { activeElement: null, addEventListener: () => {} })
})

afterEach(() => vi.unstubAllGlobals())

it.each([
  ['Add data source', () => addDataSource()],
  ['LLM settings', () => settings()],
  ['Welcome to Datagentra', () => <SetupWizard onSave={vi.fn()} />],
])('announces "%s" as a dialog named by its title, and opens it as a modal', (title, window) => {
  const html = render(window())
  const id = html.match(/<dialog[^>]*aria-labelledby="([^"]+)"/)![1]
  expect(html).toMatch(new RegExp(`<h[12] id="${id}"[^>]*>${title}</h[12]>`))
  open()
  expect(dialog.showModal).toHaveBeenCalledOnce()
})

it.each([
  ['the button that opened it', false, ['opener']],
  ['a sidebar icon, after its row shows it', true, ['row', 'opener']],
])('returns the focus to %s on close', (_, inRow, expected) => {
  const focused: string[] = []
  const row = { querySelector: () => ({ focus: () => focused.push('row') }) }
  const opener = { isConnected: true, closest: () => inRow ? row : null, focus: () => focused.push('opener') }
  vi.stubGlobal('document', { activeElement: opener })

  render(settings())
  const close = open()
  expect(focused).toEqual([])
  close()
  expect(dialog.close).toHaveBeenCalledOnce()
  expect(focused).toEqual(expected)
})

it('gives the focus to "Connect database" when the button that opened the window is gone', () => {
  const focused: string[] = []
  const opener = { isConnected: true, closest: () => null, focus: () => focused.push('opener') }
  const connect = { closest: () => null, focus: () => focused.push('connect') }
  vi.stubGlobal('document', { activeElement: opener, getElementById: (id: string) => id === 'connect-database' ? connect : null })

  render(addDataSource())
  const close = open()
  // Replacing a file removes the row of the old one while the window is open.
  opener.isConnected = false
  close()
  expect(focused).toEqual(['connect'])
})

it('returns the focus of "Add data source" to the button that opened it while it is there', () => {
  const focused: string[] = []
  const opener = { isConnected: true, closest: () => null, focus: () => focused.push('opener') }
  const connect = { closest: () => null, focus: () => focused.push('connect') }
  vi.stubGlobal('document', { activeElement: opener, body: {}, getElementById: () => connect, addEventListener: () => {} })

  render(addDataSource())
  open()()
  expect(focused).toEqual(['opener'])
})

it.each([
  ['moves it to "Connect database" when the focus is left on the page', [], true, ['opener', 'connect']],
  ['moves it there too after going to another button of the same row', ['row'], true, ['opener', 'connect']],
  ['moves it there after leaving the row and coming back', ['outside', 'row'], true, ['opener', 'connect']],
  ['leaves the focus where it is', [], false, ['opener']],
  ['leaves the focus alone after it has moved out of the row', ['outside'], true, ['opener']],
])('after the button that opened the window goes away later, %s', (_, moves, onPage, expected) => {
  const focused: string[] = []
  const inRow = {}
  const row = { querySelector: () => null, contains: (node: unknown) => node === inRow }
  const opener = { isConnected: true, closest: () => row, focus: () => focused.push('opener') }
  const connect = { closest: () => null, focus: () => focused.push('connect') }
  let changed = () => {}
  let watching = false
  vi.stubGlobal('MutationObserver', class {
    constructor(callback: () => void) { changed = () => { if (watching) callback() } }
    observe() { watching = true }
    disconnect() { watching = false }
  })
  const listeners = new Set<(event: { target: unknown }) => void>()
  const page = {
    activeElement: opener as object,
    body: {},
    getElementById: (id: string) => id === 'connect-database' ? connect : null,
    addEventListener: (_: string, listener: () => void) => listeners.add(listener),
    removeEventListener: (_: string, listener: () => void) => listeners.delete(listener),
  }
  vi.stubGlobal('document', page)

  render(addDataSource())
  open()()
  // Something else on the page changes first.
  changed()
  expect(focused).toEqual(['opener'])

  moves.forEach((to) => listeners.forEach((listener) => listener({ target: to === 'row' ? inRow : {} })))
  // The new source takes the place of the old one, and its row goes away with the button.
  opener.isConnected = false
  page.activeElement = onPage ? page.body : {}
  changed()
  changed()
  expect(focused).toEqual(expected)
  expect(listeners.size).toBe(0)
})

it('follows only once the button of a window that is closed again and again', () => {
  const row = { querySelector: () => null, contains: () => true }
  const opener = { isConnected: true, closest: () => row, focus: () => {} }
  const watching = new Set<object>()
  vi.stubGlobal('MutationObserver', class {
    observe(target: unknown) { if (target === body) watching.add(this) }
    disconnect() { watching.delete(this) }
  })
  const body = {}
  const listeners = new Set<() => void>()
  vi.stubGlobal('document', {
    activeElement: opener,
    body,
    addEventListener: (_: string, listener: () => void) => listeners.add(listener),
    removeEventListener: (_: string, listener: () => void) => listeners.delete(listener),
  })

  for (let times = 0; times < 3; times++) {
    slots.length = 0
    render(addDataSource())
    open()()
  }
  expect(watching.size).toBe(1)
  expect(listeners.size).toBe(1)
})

it.each([
  ['Add data source', (onClose: () => void) => addDataSource(vi.fn(), onClose), 1],
  ['LLM settings', (onClose: () => void) => settings(onClose), 1],
  ['Welcome to Datagentra', () => <SetupWizard onSave={vi.fn()} />, 0],
])('opens "%s" again when the browser closes it by itself, and asks the page to close it', (_, window, closed) => {
  const onClose = vi.fn()
  vi.stubGlobal('document', { querySelectorAll: () => [] })
  render(window(onClose))
  const node = { open: false, isConnected: true, showModal: vi.fn() }

  find('dialog')[0].onClose!({ currentTarget: node })
  expect(node.showModal).toHaveBeenCalledOnce()
  expect(onClose).toHaveBeenCalledTimes(closed)
})

it('asks the page once when the browser closes it in spite of "cancel"', () => {
  const onClose = vi.fn()
  render(settings(onClose))
  const { onCancel, onClose: closed } = find('dialog')[0]
  const node = { open: false, isConnected: true, showModal: vi.fn() }

  // As on a second Back: "cancel" cannot stop it, and "close" comes after.
  onCancel!({ cancelable: false, target: node, currentTarget: node, preventDefault: vi.fn() })
  closed!({ currentTarget: node })
  expect(onClose).toHaveBeenCalledOnce()
})

it('gives the focus back to the control that had it when it opens the dialog again', () => {
  render(<SetupWizard onSave={vi.fn()} />)
  const { onFocus, onClose } = find('dialog')[0]
  const focused: string[] = []
  const control = (name: string) => ({ focus: () => { focused.push(name); onFocus!({ target: control(name) }) } })
  // Opening the dialog puts the focus on its first control.
  const node = { open: false, isConnected: true, showModal: () => control('first').focus() }

  control('second').focus()
  onClose!({ currentTarget: node })
  expect(focused).toEqual(['second', 'first', 'second'])
})

it.each([
  ['the page has taken it away', { open: false, isConnected: false }],
  ['it is open again', { open: true, isConnected: true }],
])('ignores the notice that the dialog closed when %s', (_, state) => {
  const onClose = vi.fn()
  render(settings(onClose))
  const node = { ...state, showModal: vi.fn() }

  find('dialog')[0].onClose!({ currentTarget: node })
  expect(node.showModal).not.toHaveBeenCalled()
  expect(onClose).not.toHaveBeenCalled()
})

it('announces a failed save of the wizard', async () => {
  answerModels()
  const draw = () => render(<SetupWizard onSave={async () => { throw new Error('Disk full.') }} />)
  draw()
  // The second card picks Ollama.
  find('button')[1].onClick!()
  draw()
  effects[effects.length - 1]()
  await vi.waitFor(() => expect(draw()).toContain('llama3:8b'))
  find('button').find((props) => Array.isArray(props.children) && props.children[0] === 'Use ')!.onClick!()
  await vi.waitFor(() => expect(draw()).toMatch(/<div role="alert"[^>]*>Disk full\.<\/div>/))
})

it.each([
  ['wizard', false, 'Ollama is not running or not reachable'],
  ['wizard', true, 'Ollama is running — 2 models available'],
  ['settings', false, 'Ollama not reachable'],
  ['settings', true, '2 models available'],
])('announces the state of Ollama in the %s (running: %s)', async (where, running, message) => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ running, models: running ? LOCAL_MODELS : [] })))
  const draw = () => render(where === 'wizard' ? <SetupWizard onSave={vi.fn()} /> : settings())
  draw()
  // The second card of the wizard, and the second choice of the settings, pick Ollama.
  if (where === 'wizard') find('button')[1].onClick!()
  else find('button').filter((props) => props['aria-pressed'] !== undefined)[1].onClick!()
  draw()
  // The wizard asks from its last part; the settings, from the window itself, which comes first.
  effects[where === 'wizard' ? effects.length - 1 : 0]()
  await vi.waitFor(() => expect(draw()).toMatch(new RegExp(`<span role="status"[^>]*>${message}</span>`)))
})

it.each([
  ['Add data source', (onClose: () => void) => addDataSource(vi.fn(), onClose)],
  ['LLM settings', (onClose: () => void) => settings(onClose)],
])('closes "%s" with Escape, and with no other key', (_, window) => {
  const onClose = vi.fn()
  // No rename is open.
  vi.stubGlobal('document', { querySelectorAll: () => [] })
  render(window(onClose))

  const enter = press('Enter')
  expect(enter.preventDefault).not.toHaveBeenCalled()
  expect(enter.stopPropagation).not.toHaveBeenCalled()
  expect(onClose).not.toHaveBeenCalled()

  const escape = press('Escape')
  // The browser must not close the dialog on its own, behind the back of the page.
  expect(escape.preventDefault).toHaveBeenCalledOnce()
  // Nor may what is under the window, such as a pending deletion, use the same key.
  expect(escape.stopPropagation).toHaveBeenCalledOnce()
  expect(onClose).toHaveBeenCalledOnce()
})

it('keeps the setup wizard open on Escape', () => {
  render(<SetupWizard onSave={vi.fn()} />)
  const escape = press('Escape')
  expect(escape.preventDefault).toHaveBeenCalledOnce()
  expect(escape.stopPropagation).toHaveBeenCalledOnce()
})

it.each([
  ['closes the settings', (onClose: () => void) => settings(onClose), 1],
  ['keeps the setup wizard open', () => <SetupWizard onSave={vi.fn()} />, 0],
])('%s on Escape when the focus is on nothing', (_, window, closed) => {
  const listeners = new Set<(event: object) => void>()
  const body = {}
  vi.stubGlobal('document', {
    body,
    querySelectorAll: () => [],
    addEventListener: (_: string, listener: () => void) => listeners.add(listener),
    removeEventListener: (_: string, listener: () => void) => listeners.delete(listener),
  })
  const onClose = vi.fn()
  render(window(onClose))
  const cleanups = effects.map((effect) => effect())
  const pressOn = (target: object, key: string) => {
    const preventDefault = vi.fn()
    listeners.forEach((listener) => listener({ key, target, preventDefault }))
    return preventDefault
  }

  expect(pressOn(body, 'Enter')).not.toHaveBeenCalled()
  // The window itself hears the keys pressed inside it.
  expect(pressOn({}, 'Escape')).not.toHaveBeenCalled()
  expect(onClose).not.toHaveBeenCalled()
  expect(pressOn(body, 'Escape')).toHaveBeenCalledOnce()
  expect(onClose).toHaveBeenCalledTimes(closed)

  cleanups.forEach((cleanup) => cleanup?.())
  expect(listeners.size).toBe(0)
})

it('follows a request of the browser to close the dialog, but not the one of a file picker inside it', () => {
  const onClose = vi.fn()
  render(settings(onClose))
  const { onCancel } = find('dialog')[0]
  const node = {}

  onCancel!({ cancelable: true, target: {}, currentTarget: node, preventDefault: vi.fn() })
  expect(onClose).not.toHaveBeenCalled()

  const preventDefault = vi.fn()
  onCancel!({ cancelable: true, target: node, currentTarget: node, preventDefault })
  expect(preventDefault).toHaveBeenCalledOnce()
  expect(onClose).toHaveBeenCalledOnce()
})

it('gives every field of the connection form its label', () => {
  const draw = remoteForm()
  draw()
  expectLabelled(['db-host', 'db-port', 'db-database', 'db-user', 'db-password', 'db-name'])
})

it('connects when the form is submitted, once, and only with the required fields', async () => {
  let fail: (error: Error) => void = () => {}
  const onConnect = vi.fn(() => new Promise<never>((_, reject) => { fail = reject }))
  const draw = remoteForm(onConnect)
  const connectButton = () => find('button').find((props) => props.type === 'submit')!

  draw()
  expect(connectButton().disabled).toBe(true)
  await submit()
  expect(onConnect).not.toHaveBeenCalled()

  type('db-database', 'ventas')
  draw()
  type('db-user', 'ana')
  draw()
  expect(connectButton().disabled).toBe(false)
  expect(connectButton()['aria-disabled']).toBe(false)

  const pending = submit()
  draw()
  // A disabled button would lose the focus.
  expect(connectButton().disabled).toBe(false)
  expect(connectButton()['aria-disabled']).toBe(true)
  await submit()
  expect(onConnect).toHaveBeenCalledOnce()
  expect(onConnect).toHaveBeenCalledWith(expect.objectContaining({ db_type: 'postgres', database: 'ventas', user: 'ana' }))

  fail(new Error('Password rejected.'))
  await pending
  expect(draw()).toMatch(/role="alert"[^>]*>.*Password rejected\./)
})

it('labels the API key of the settings and announces its errors', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: 'Invalid API key.' }, { status: 401 })))
  render(settings())
  expectLabelled(['settings-api-key'])
  // Loads the models of the stored key, as on opening.
  effects[0]()
  await vi.waitFor(() => expect(render(settings())).toMatch(/<p role="alert"[^>]*>Invalid API key\.<\/p>/))
})

it('announces a failed save of the settings', async () => {
  const window = () => <SettingsModal current={null} onSave={async () => { throw new Error('Disk full.') }} onClose={() => {}} />
  render(window())
  await find('button').find((props) => props.children === 'Save')!.onClick!()
  expect(render(window())).toMatch(/<div role="alert"[^>]*>Disk full\.<\/div>/)
})

it('labels the API key of the wizard and announces its errors', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: 'Invalid API key.' }, { status: 401 })))
  const window = () => <SetupWizard onSave={vi.fn()} />
  render(window())
  // The first card picks OpenAI.
  find('button')[0].onClick!()
  render(window())
  expectLabelled(['setup-api-key'])

  type('setup-api-key', 'sk-123456789012345678901234')
  render(window())
  find('button').find((props) => props.children === 'Validate key & list models')!.onClick!()
  await vi.waitFor(() => expect(render(window())).toMatch(/<p role="alert"[^>]*>Invalid API key\.<\/p>/))
})

it('keeps the focus in the window when the control that had it is disabled or removed', () => {
  let changed = () => {}
  const observer = { observe: vi.fn(), disconnect: vi.fn() }
  vi.stubGlobal('MutationObserver', class {
    constructor(callback: () => void) { changed = callback }
    observe = observer.observe
    disconnect = observer.disconnect
  })
  // The first one with the focus is also what opened the window, so it takes it back on close.
  const control = (disabled: boolean) => ({ matches: () => disabled, isConnected: true, closest: () => null, focus: vi.fn() })
  const body = control(false)
  const page = { activeElement: control(false) }
  vi.stubGlobal('document', page)
  dialog.contains.mockImplementation((node) => node !== body)

  expect(render(settings())).toMatch(/<dialog[^>]*tabindex="-1"/)
  const close = open()
  expect(observer.observe).toHaveBeenCalledWith(dialog, { subtree: true, childList: true, attributeFilter: ['disabled'] })

  changed()
  expect(dialog.focus).not.toHaveBeenCalled()
  // Removed: the browser leaves the focus on the page.
  page.activeElement = body
  changed()
  expect(dialog.focus).toHaveBeenCalledTimes(1)
  // Disabled: for a moment the browser still gives the control as the focused one.
  page.activeElement = control(true)
  changed()
  expect(dialog.focus).toHaveBeenCalledTimes(2)

  close()
  expect(observer.disconnect).toHaveBeenCalledOnce()
})

const MODELS = [{ id: 'gpt-4o-mini', name: 'gpt-4o-mini' }, { id: 'gpt-4o', name: 'gpt-4o' }]
const LOCAL_MODELS = [{ name: 'qwen2.5:7b', size: 4e9 }, { name: 'llama3:8b', size: 5e9 }]

const answerModels = () => vi.stubGlobal('fetch', vi.fn(async (url: string) => Response.json(
  url.includes('ollama') ? { running: true, models: LOCAL_MODELS } : { models: MODELS },
)))

// The buttons that can be chosen, with whether each one says that it is.
const choices = () => find('button').filter((props) => props['aria-pressed'] !== undefined)
const pressed = () => choices().map((props) => props['aria-pressed'])

it('names the provider and model choices of the settings, and says which one is chosen', async () => {
  answerModels()
  const draw = () => render(settings())
  const first = draw()
  expect(first).toMatch(/<span id="settings-provider-label"[^>]*>Provider<\/span><div role="group" aria-labelledby="settings-provider-label"/)
  expect(pressed()).toEqual([true, false])

  effects[0]()
  await vi.waitFor(() => expect(draw()).toContain('gpt-4o-mini'))
  expect(draw()).toMatch(/<span id="settings-model-label"[^>]*>Model<\/span>.*<div role="group" aria-labelledby="settings-model-label"/)
  expect(pressed()).toEqual([true, false, true, false])
  choices()[3].onClick!()
  draw()
  expect(pressed()).toEqual([true, false, false, true])

  // Ollama
  choices()[1].onClick!()
  draw()
  effects[0]()
  await vi.waitFor(() => expect(draw()).toContain('llama3:8b'))
  expect(draw()).toMatch(/<div role="group" aria-label="Model"/)
  expect(pressed()).toEqual([false, true, true, false])
  choices()[3].onClick!()
  draw()
  expect(pressed()).toEqual([false, true, false, true])
})

it('keeps the focus on Save while it saves, and saves once', async () => {
  answerModels()
  let fail: (error: Error) => void = () => {}
  const onSave = vi.fn(() => new Promise<never>((_, reject) => { fail = reject }))
  const draw = () => render(<SettingsModal current={null} onSave={onSave} onClose={() => {}} />)
  const save = () => find('button').find((props) => props['aria-disabled'] !== undefined)!

  draw()
  effects[0]()
  await vi.waitFor(() => expect(draw()).toContain('gpt-4o-mini'))
  expect(save().disabled).toBe(false)
  const pending = save().onClick!() as unknown as Promise<void>
  draw()
  expect(save().disabled).toBe(false)
  expect(save()['aria-disabled']).toBe(true)
  save().onClick!()
  expect(onSave).toHaveBeenCalledOnce()

  fail(new Error('Disk full.'))
  await pending
  draw()
  expect(save()['aria-disabled']).toBe(false)
})

it('names the model choices of the wizard, and says which one is chosen', async () => {
  answerModels()
  const draw = () => render(<SetupWizard onSave={vi.fn()} />)
  draw()
  // The first card picks OpenAI.
  find('button')[0].onClick!()
  draw()
  type('setup-api-key', 'sk-123456789012345678901234')
  draw()
  find('button').find((props) => props.children === 'Validate key & list models')!.onClick!()
  await vi.waitFor(() => expect(draw()).toContain('gpt-4o-mini'))
  expect(draw()).toMatch(/<div role="group" aria-label="Select a model"/)
  expect(pressed()).toEqual([true, false])
  choices()[1].onClick!()
  draw()
  expect(pressed()).toEqual([false, true])

  // Back to the start, with the state that the test keeps by position, and then Ollama.
  slots.length = 0
  draw()
  find('button')[1].onClick!()
  draw()
  effects[effects.length - 1]()
  await vi.waitFor(() => expect(draw()).toContain('llama3:8b'))
  expect(draw()).toMatch(/<p id="setup-models-label"[^>]*>Select a model<\/p><div role="group" aria-labelledby="setup-models-label"/)
  expect(pressed()).toEqual([true, false])
  choices()[1].onClick!()
  draw()
  expect(pressed()).toEqual([false, true])
})
