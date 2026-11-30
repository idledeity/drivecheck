import { useCallback, useEffect, useRef, useState } from "react"
import { createPortal } from "react-dom"
import { IconBell, IconX } from "@tabler/icons-react"
import NotificationRow from "./NotificationRow"
import { useNotifications } from "./notificationsContext"
import type { AppNotification, ChannelsResponse } from "./types"
import "./NotificationBell.css"

const PAGE = 50
const REFRESH_MS = 10_000

type Filter = "all" | "warning"

/**
 * The header's bell: the count of unread warnings and criticals (a quiet dot
 * when only quieter ones are unread), and a panel with the whole log.
 * Opening a notification marks it read; "Mark all read" clears the rest.
 */
export default function NotificationBell() {
  const { alerts, ack, refresh } = useNotifications()
  const [open, setOpen] = useState(false)
  const [top, setTop] = useState(0)
  const buttonRef = useRef<HTMLButtonElement>(null)
  const panelRef = useRef<HTMLDivElement>(null)

  const unacked = alerts.unacked
  const loud = (unacked.warning ?? 0) + (unacked.critical ?? 0)
  const quiet = (unacked.info ?? 0) + (unacked.notice ?? 0)
  const tone = (unacked.critical ?? 0) > 0 ? "critical" : loud > 0 ? "warning" : null

  const toggle = () => {
    const rect = buttonRef.current?.getBoundingClientRect()
    if (rect) setTop(rect.bottom + 6)
    setOpen(o => !o)
  }

  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => {
      const t = e.target as Node
      if (!panelRef.current?.contains(t) && !buttonRef.current?.contains(t)) setOpen(false)
    }
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false) }
    document.addEventListener("mousedown", close)
    document.addEventListener("keydown", esc)
    return () => {
      document.removeEventListener("mousedown", close)
      document.removeEventListener("keydown", esc)
    }
  }, [open])

  const label = loud > 0 ? `Notifications: ${loud} unread warning${loud === 1 ? "" : "s"}` : quiet > 0 ? "Notifications: unread" : "Notifications"
  return (
    <>
      <button ref={buttonRef} className={`gc-btn ntf-bell${open ? " active" : ""}`} onClick={toggle} title={label} aria-label={label} aria-expanded={open}>
        <span className="ntf-bell-icon">
          <IconBell size={13} />
          {loud > 0 && <span className={`ntf-bell-count ntf-bell-${tone}`}>{loud > 99 ? "99+" : loud}</span>}
          {loud === 0 && quiet > 0 && <span className="ntf-bell-dot" />}
        </span>
        <span>Notifications</span>
      </button>
      {open && createPortal(
        <div ref={panelRef} className="ntf-panel" style={{ top }} role="dialog" aria-label="Notifications">
          <NotificationPanel onClose={() => setOpen(false)} ack={ack} refresh={refresh} unread={loud + quiet} />
        </div>,
        document.body,
      )}
    </>
  )
}

function NotificationPanel({ onClose, ack, refresh, unread }: {
  onClose: () => void
  ack: (ids?: number[]) => Promise<void>
  refresh: () => void
  unread: number
}) {
  const [filter, setFilter] = useState<Filter>("all")
  const [items, setItems] = useState<AppNotification[] | null>(null)
  const [more, setMore] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [channelNames, setChannelNames] = useState<Record<string, string>>({})

  const query = filter === "warning" ? "&min_severity=warning" : ""
  const load = useCallback(() => {
    fetch(`/api/notifications?limit=${PAGE}${query}`)
      .then(r => r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`)))
      .then(data => {
        if (!Array.isArray(data?.notifications)) throw new Error("unexpected reply")
        // Keep older pages already loaded: replace only the newest page.
        setItems(prev => {
          const fresh: AppNotification[] = data.notifications
          if (!prev || prev.length <= PAGE) return fresh
          const oldest = fresh.length ? fresh[fresh.length - 1].id : Infinity
          return [...fresh, ...prev.filter(n => n.id < oldest)]
        })
        setMore(prev => prev || data.notifications.length === PAGE)
        setError(null)
      })
      .catch(() => setError("Couldn't load notifications"))
  }, [query])

  useEffect(() => {
    load()
    const id = setInterval(load, REFRESH_MS)
    return () => clearInterval(id)
  }, [load])

  useEffect(() => {
    fetch("/api/notifications/channels")
      .then(r => r.ok ? r.json() : null)
      .then((data: ChannelsResponse | null) => {
        if (Array.isArray(data?.channels)) setChannelNames(Object.fromEntries(data.channels.map(c => [c.id, c.name])))
      })
      .catch(() => {})
  }, [])

  const loadOlder = () => {
    if (!items?.length) return
    fetch(`/api/notifications?limit=${PAGE}&before=${items[items.length - 1].id}${query}`)
      .then(r => r.json())
      .then(data => {
        if (!Array.isArray(data?.notifications)) throw new Error("unexpected reply")
        setItems(prev => [...(prev ?? []), ...data.notifications])
        setMore(data.notifications.length === PAGE)
      })
      .catch(() => setError("Couldn't load older notifications"))
  }

  const markRead = (ids?: number[]) => {
    const now = new Date().toISOString()
    setItems(prev => prev?.map(n => (ids === undefined || ids.includes(n.id)) && n.acked_at === null ? { ...n, acked_at: now } : n) ?? prev)
    ack(ids).then(refresh)
  }

  const changeFilter = (f: Filter) => {
    if (f === filter) return
    setItems(null)
    setMore(false)
    setFilter(f)
  }
  return (
    <>
      <div className="ntf-panel-head">
        <span className="ntf-panel-title">Notifications</span>
        <div className="ntf-filter" role="group" aria-label="Show">
          <button className={filter === "all" ? "active" : ""} onClick={() => changeFilter("all")}>All</button>
          <button className={filter === "warning" ? "active" : ""} onClick={() => changeFilter("warning")}>Warnings</button>
        </div>
        <button className="tinted-btn tinted-btn-sm tint-cy" onClick={() => markRead()} disabled={unread === 0}>
          Mark all read
        </button>
        <button className="icon-btn ntf-panel-close" onClick={onClose} aria-label="Close"><IconX size={14} /></button>
      </div>
      <div className="ntf-panel-list">
        {error && <div className="ntf-panel-empty">{error}</div>}
        {!error && items === null && <div className="ntf-panel-empty">Loading…</div>}
        {!error && items?.length === 0 && (
          <div className="ntf-panel-empty">
            {filter === "warning" ? "No warnings." : "Nothing yet."} DriveCheck notes here when a drive's health, sector
            counts, self-tests or temperature change, and when tasks finish.
          </div>
        )}
        {items?.map(n => (
          <NotificationRow key={n.id} n={n} channelNames={channelNames} onRead={id => markRead([id])} />
        ))}
        {more && <button className="ntf-more" onClick={loadOlder}>Show older</button>}
      </div>
    </>
  )
}
