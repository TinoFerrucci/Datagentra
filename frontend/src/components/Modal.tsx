import { useCallback, useEffect, useRef } from 'react'
import type { ReactNode } from 'react'

interface ModalProps {
  /** Id of the heading that names the window. */
  titleId: string
  /** Closes the window on Escape. Without it, the window stays open. */
  onClose?: () => void
  /** Id of the control that gets the focus on close if the one that opened the window is gone. */
  fallbackFocusId?: string
  children: ReactNode
}

// Only one closed window is followed, so closing one again and again does not add up.
let stopFollowing = () => {}

// A window over the page. The browser keeps the rest of the page out of reach while it is open.
export function Modal({ titleId, onClose, fallbackFocusId, children }: ModalProps) {
  const close = useRef<() => void>()
  const lastFocused = useRef<HTMLElement>()

  // React calls it with the dialog when it is on the page, and with null just before taking it away.
  // Not a layout effect: rendered without a browser, React warns about those and calls the components
  // again to write the warning, which moves the state that the tests keep by position.
  const ref = useCallback((dialog: HTMLDialogElement | null) => {
    if (!dialog) return close.current?.()
    const opener = document.activeElement as HTMLElement | null
    dialog.showModal()
    // The browser drops the focus on the page when the control that has it is removed or disabled.
    // The window takes it then.
    const observer = new MutationObserver(() => {
      const focused = document.activeElement!
      if (!dialog.contains(focused) || focused.matches(':disabled')) dialog.focus()
    })
    observer.observe(dialog, { subtree: true, childList: true, attributeFilter: ['disabled'] })
    close.current = () => {
      observer.disconnect()
      dialog.close()
      const target = fallbackFocusId && !opener?.isConnected ? document.getElementById(fallbackFocusId) : opener
      // A sidebar icon is hidden until its row has the focus, so the row's first button takes it before.
      target?.closest('.group')?.querySelector('button')?.focus()
      target?.focus()
      // It may be removed later, as the row of a replaced file once the new one is active.
      const row = target === opener ? opener?.closest('.group') : null
      if (!fallbackFocusId || !opener || !row) return
      stopFollowing()
      let inRow = true
      const follow = (event: FocusEvent) => { inRow = row.contains(event.target as Node) }
      document.addEventListener('focusin', follow)
      const removal = new MutationObserver(() => {
        if (opener.isConnected) return
        stopFollowing()
        // Focus that has left the row for somewhere else stays there.
        if (inRow && document.activeElement === document.body) document.getElementById(fallbackFocusId)?.focus()
      })
      removal.observe(document.body, { subtree: true, childList: true })
      stopFollowing = () => {
        removal.disconnect()
        document.removeEventListener('focusin', follow)
      }
    }
  }, [fallbackFocusId])

  // The focus is on nothing after Tab goes round the window, and then only the page gets the key.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.target !== document.body) return
      event.preventDefault()
      onClose?.()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      tabIndex={-1}
      onFocus={(event) => { lastFocused.current = event.target as HTMLElement }}
      // Escape never reaches the browser, which can close the dialog by itself on a second press.
      onKeyDownCapture={(event) => { if (event.key === 'Escape') event.preventDefault() }}
      // A control inside that uses Escape stops it. The rest of the page does not get it either.
      onKeyDown={(event) => {
        if (event.key !== 'Escape') return
        event.stopPropagation()
        onClose?.()
      }}
      onCancel={(event) => {
        // A file field inside also sends "cancel" when its file picker is dismissed.
        // One that cannot be cancelled is left to "close", which comes next.
        if (event.target !== event.currentTarget || !event.cancelable) return
        event.preventDefault()
        onClose?.()
      }}
      // The browser can close it without "cancel", as on a second Back on Android. It opens again,
      // and the page decides whether it goes away.
      onClose={(event) => {
        const node = event.currentTarget
        // Also sent when the page is the one that closes it.
        if (node.open || !node.isConnected) return
        // Read before opening, which moves the focus to the first control.
        const focused = lastFocused.current
        node.showModal()
        focused?.focus()
        onClose?.()
      }}
      className="fixed inset-0 m-0 h-full max-h-none w-full max-w-none items-center justify-center border-0 p-4 text-foreground bg-foreground/20 dark:bg-black/55 backdrop-blur-[2px] backdrop:bg-transparent outline-none open:flex"
    >
      {children}
    </dialog>
  )
}
