import { expect, it } from 'vitest'
import { loadConfigFromFile } from 'vite'

it('serves the page only to this machine unless --host says otherwise', async () => {
  const loaded = await loadConfigFromFile({ command: 'serve', mode: 'development' })

  expect(loaded?.config.server?.host).toBe('127.0.0.1')
})
