import { useState } from "react"
import { IconAlertOctagon, IconAlertTriangle, IconCircleCheck, IconInfoCircle } from "@tabler/icons-react"
import AsOf from "./AsOf"
import { SEVERITY_LABELS, titleWithoutDrive } from "./notificationsContext"
import type { AppNotification, NotificationDelivery } from "./types"
import "./NotificationRow.css"

export function SeverityIcon({ severity, size = 13 }: { severity: string; size?: number }) {
  const Icon = severity === "critical" ? IconAlertOctagon
    : severity === "warning" ? IconAlertTriangle
    : severity === "notice" ? IconCircleCheck
    : IconInfoCircle
  return <Icon size={size} className={`ntf-sev-icon ntf-sev-${severity}`} aria-label={SEVERITY_LABELS[severity]} />
}

function deliveryText(d: NotificationDelivery, channelName: string): string {
  if (d.status === "sent") return `Sent to ${channelName}`
  if (d.status === "skipped") return `Not sent to ${channelName}: ${d.error}`
  if (d.status === "pending") return d.attempts > 0
    ? `${channelName}: retrying (attempt ${d.attempts} failed: ${d.error})`
    : `${channelName}: sending…`
  return `${channelName}: failed — ${d.error}`
}

/**
 * One notification: severity icon, title, age; click to show its body and
 * where it was sent. Unread ones carry a dot. Expanding an unread one marks
 * it read (onRead).
 */
export default function NotificationRow({ n, channelNames, hideDrive = false, onRead }: {
  n: AppNotification
  /** channel id → name, for the delivery lines; unknown ids show as the id. */
  channelNames?: Record<string, string>
  /** The drive is already shown (a card's popover): drop the title's drive prefix. */
  hideDrive?: boolean
  onRead?: (id: number) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const unread = n.acked_at === null
  const closed = n.key !== null && !n.open && !n.resolves
  const toggle = () => {
    setExpanded(e => !e)
    if (unread && !expanded) onRead?.(n.id)
  }
  return (
    <div className={`ntf-row ntf-${n.severity}${unread ? " unread" : ""}${expanded ? " expanded" : ""}`}>
      <button className="ntf-head" onClick={toggle} aria-expanded={expanded}>
        <span className="ntf-unread-dot" aria-label={unread ? "Unread" : undefined} />
        <SeverityIcon severity={n.severity} />
        <span className="ntf-title">{hideDrive ? titleWithoutDrive(n) : n.title}</span>
        {n.open && <span className="ntf-tag ntf-tag-open" title="This condition is still current">current</span>}
        {closed && <span className="ntf-tag" title="A later notification about the same thing replaced this one">superseded</span>}
        <AsOf at={n.created_at} className="ntf-age" />
      </button>
      {expanded && (
        <div className="ntf-detail">
          {n.body && <div className="ntf-body">{n.body}</div>}
          {n.deliveries.length > 0
            ? (
              <ul className="ntf-deliveries">
                {n.deliveries.map(d => (
                  <li key={d.channel_id} className={`ntf-delivery ntf-delivery-${d.status}`}>
                    {deliveryText(d, channelNames?.[d.channel_id] ?? d.channel_id)}
                  </li>
                ))}
              </ul>
            )
            : <div className="ntf-deliveries-none">Not sent anywhere: no channel takes this kind or severity.</div>}
        </div>
      )}
    </div>
  )
}
