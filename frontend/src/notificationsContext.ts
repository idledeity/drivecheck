import { createContext, useContext } from "react"
import type { AppNotification, NotificationAlerts } from "./types"

export type NotificationsContextValue = {
  /** App's polled /api/notifications/alerts. */
  alerts: NotificationAlerts
  /** Fetch alerts now (after something changed them). */
  refresh: () => void
  /** Mark notifications read: these ids, or every unread one. */
  ack: (ids?: number[]) => Promise<void>
}

const EMPTY: NotificationAlerts = { unacked: {}, drives: {} }
const NO_ALERTS: AppNotification[] = []

// The no-op default keeps components usable outside App (tests, previews).
export const NotificationsContext = createContext<NotificationsContextValue>({
  alerts: EMPTY,
  refresh: () => {},
  ack: () => Promise.resolve(),
})

export function useNotifications(): NotificationsContextValue {
  return useContext(NotificationsContext)
}

/** A drive card's alerts (stable empty array when it has none). */
export function useDriveAlerts(guid: string): AppNotification[] {
  return useContext(NotificationsContext).alerts.drives[guid] ?? NO_ALERTS
}

export const SEVERITY_ORDER = ["info", "notice", "warning", "critical"] as const

export const SEVERITY_LABELS: Record<string, string> = {
  info: "Info", notice: "Notice", warning: "Warning", critical: "Critical",
}

/** What each minimum means, for the channel form. */
export const SEVERITY_HELP: Record<string, string> = {
  info: "Everything, including conditions clearing and DriveCheck starting",
  notice: "Also tasks and batches finishing, drives added or removed",
  warning: "Something got worse: failed tasks, rising sector counts, health dropping, heat",
  critical: "Only urgent: a drive failing, or sector counts still rising",
}

export function worstSeverity(items: { severity: string }[]): string | null {
  let worst = -1
  for (const n of items) worst = Math.max(worst, SEVERITY_ORDER.indexOf(n.severity as typeof SEVERITY_ORDER[number]))
  return worst < 0 ? null : SEVERITY_ORDER[worst]
}

/** A drive event's title without its "<drive name>: " prefix, where the drive is already shown. */
export function titleWithoutDrive(n: AppNotification): string {
  if (!n.drive_guid) return n.title
  const i = n.title.indexOf(": ")
  return i > 0 ? n.title.slice(i + 2) : n.title
}
