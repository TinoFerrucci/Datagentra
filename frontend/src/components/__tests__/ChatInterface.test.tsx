import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { ChatInterface } from '@/components/ChatInterface'
import type { AgentResponse, ChatMessage } from '@/hooks/useDatagentra'

vi.mock('@/components/charts/DynamicChart', () => ({ DynamicChart: () => null }))
vi.mock('@/components/SyntaxHighlighter', () => ({
  SyntaxHighlighter: ({ code, language }: { code: string; language: string }) => (
    <pre data-language={language}>{code}</pre>
  ),
}))

function renderError(error: Partial<ChatMessage>) {
  const message: ChatMessage = {
    id: 'error',
    type: 'error',
    content: 'Summary failed.',
    response: { sql: 'SELECT previously_streamed' } as AgentResponse,
    timestamp: new Date(0),
    ...error,
  }
  return renderToStaticMarkup(
    <ChatInterface
      messages={[message]}
      isLoading={false}
      onAsk={() => {}}
      onNew={() => {}}
      llmInfo={null}
      activeSourceName="Test"
      suggestions={[]}
      onFetchSuggestions={async () => {}}
    />,
  )
}

it('shows the driver text and the explicit failed SQL without expanding the error', () => {
  const html = renderError({
    content: 'Query failed after 2 retries.',
    dbError: 'Unknown column <missing>',
    failedSql: 'SELECT missing',
  })

  expect(html).toContain('Query failed after 2 retries.')
  expect(html).toContain('Unknown column &lt;missing&gt;')
  expect(html).toContain('<pre data-language="sql">SELECT missing</pre>')
  expect(html).toContain('aria-label="Copy SQL"')
  expect(html).not.toContain('SELECT previously_streamed')
})

it('does not expose previously streamed SQL for other errors', () => {
  const html = renderError({})

  expect(html).toContain('Summary failed.')
  expect(html).not.toContain('SELECT previously_streamed')
  expect(html).not.toContain('Copy SQL')
})
