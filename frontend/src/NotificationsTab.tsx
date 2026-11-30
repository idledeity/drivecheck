import { useCallback, useEffect, useState } from "react"
import { IconInfoCircle, IconPencil, IconPlus, IconSend, IconTrash } from "@tabler/icons-react"
import HoverReveal from "./HoverReveal"
import AsOf from "./AsOf"
import { useConfirm } from "./confirmContext"
import { SEVERITY_HELP, SEVERITY_LABELS, SEVERITY_ORDER } from "./notificationsContext"
import type { ChannelType, ChannelsResponse, NotificationChannel, Severity } from "./types"
import "./NotificationsTab.css"

/** A channel as the form edits it: everything as typed, secrets blank unless being replaced. */
type Draft = {
  type: ChannelType
  name: string
  enabled: boolean
  min_severity: Severity
  kinds: string[] | null
  mode: "smtp" | "sendmail"
  to: string
  from: string
  smtp_host: string
  smtp_port: string
  smtp_security: "starttls" | "tls" | "none"
  smtp_username: string
  smtp_password: string
  clear_smtp_password: boolean
  preset: "json" | "ntfy" | "gotify"
  url: string
  token: string
  clear_token: boolean
}

const TYPE_LABELS: Record<ChannelType, string> = {
  webhook: "Push / webhook",
  email: "Email",
  script: "Script",
  log: "System log",
}

const TYPE_HELP: Record<ChannelType, string> = {
  webhook: "ntfy or Gotify push to your phone, or JSON to Home Assistant, n8n, Node-RED or your own endpoint.",
  email: "Through a mail server, or this machine's own mail system.",
  script: "Runs the program set in the config file, with the notification as JSON on stdin.",
  log: "Writes to the system log at the matching priority (journalctl -t drivecheck).",
}

const PRESET_LABELS = { ntfy: "ntfy", gotify: "Gotify", json: "JSON" } as const

function newDraft(type: ChannelType): Draft {
  return {
    type, name: type === "webhook" ? "Phone (ntfy)" : TYPE_LABELS[type], enabled: true,
    min_severity: "warning", kinds: null,
    mode: "smtp", to: "", from: "", smtp_host: "", smtp_port: "587", smtp_security: "starttls",
    smtp_username: "", smtp_password: "", clear_smtp_password: false,
    preset: "ntfy", url: "", token: "", clear_token: false,
  }
}

function draftFrom(c: NotificationChannel): Draft {
  return {
    ...newDraft(c.type),
    name: c.name, enabled: c.enabled, min_severity: c.min_severity, kinds: c.kinds,
    mode: c.mode ?? "smtp", to: (c.to ?? []).join(", "), from: c.from ?? "",
    smtp_host: c.smtp_host ?? "", smtp_port: String(c.smtp_port ?? 587), smtp_security: c.smtp_security ?? "starttls",
    smtp_username: c.smtp_username ?? "",
    preset: c.preset ?? "ntfy", url: c.url ?? "",
  }
}

/** The request body for a draft: only its type's fields; a blank secret is kept, a cleared one sent as "". */
function bodyFrom(d: Draft, creating: boolean): Record<string, unknown> {
  const body: Record<string, unknown> = { name: d.name, enabled: d.enabled, min_severity: d.min_severity, kinds: d.kinds }
  if (creating) body.type = d.type
  if (d.type === "email") {
    Object.assign(body, {
      mode: d.mode, to: d.to, from: d.from.trim(),
      smtp_host: d.smtp_host.trim(), smtp_port: Number(d.smtp_port), smtp_security: d.smtp_security,
      smtp_username: d.smtp_username.trim(),
    })
    if (d.smtp_password) body.smtp_password = d.smtp_password
    else if (d.clear_smtp_password) body.smtp_password = ""
  }
  if (d.type === "webhook") {
    Object.assign(body, { preset: d.preset, url: d.url.trim() })
    if (d.token) body.token = d.token
    else if (d.clear_token) body.token = ""
  }
  return body
}

function summary(c: NotificationChannel, data: ChannelsResponse): string {
  switch (c.type) {
    case "log": return "journalctl -t drivecheck"
    case "script": return data.script_command ?? "No script set in the config file"
    case "email": {
      const to = (c.to ?? []).join(", ")
      return c.mode === "sendmail" ? `This machine's mail → ${to}` : `${c.smtp_host}:${c.smtp_port} → ${to}`
    }
    case "webhook": return `${PRESET_LABELS[c.preset ?? "json"]} · ${c.url}`
  }
}

type TestResult = { sending: true } | { sending: false; ok: boolean; error: string | null; at: string }

/**
 * Settings › Notifications: where notifications go. One row per channel
 * (status of its last delivery, enable switch, Send test, edit, delete) and
 * a form to add or change one. Unsaved form edits count as dirty, so
 * closing Settings asks first (onDirtyChange).
 */
export default function NotificationsTab({ onDirtyChange }: { onDirtyChange: (dirty: boolean) => void }) {
  const confirm = useConfirm()
  const [data, setData] = useState<ChannelsResponse | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [editing, setEditing] = useState<{ id: string | null; draft: Draft; original: string } | null>(null)
  const [choosingType, setChoosingType] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [tests, setTests] = useState<Record<string, TestResult>>({})

  const load = useCallback(() => {
    fetch("/api/notifications/channels")
      .then(r => r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`)))
      .then(d => {
        if (!Array.isArray(d?.channels)) throw new Error("unexpected reply")
        setData(d)
        setLoadError(null)
      })
      .catch(() => setLoadError("Couldn't load notification channels"))
  }, [])
  useEffect(() => {
    load()
    const id = setInterval(load, 15_000)  // delivery status dots
    return () => clearInterval(id)
  }, [load])

  const dirty = editing !== null && JSON.stringify(editing.draft) !== editing.original
  useEffect(() => { onDirtyChange(dirty) }, [dirty, onDirtyChange])

  const startEdit = (id: string | null, draft: Draft) => {
    setEditing({ id, draft, original: JSON.stringify(draft) })
    setSaveError(null)
    setChoosingType(false)
  }

  const cancelEdit = async () => {
    if (dirty && !await confirm({ title: "Discard changes to this channel?", confirmLabel: "Discard changes", cancelLabel: "Keep editing" })) return
    setEditing(null)
    setSaveError(null)
  }

  const save = () => {
    if (!editing) return
    setSaving(true)
    setSaveError(null)
    const creating = editing.id === null
    fetch(creating ? "/api/notifications/channels" : `/api/notifications/channels/${editing.id}`, {
      method: creating ? "POST" : "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyFrom(editing.draft, creating)),
    })
      .then(r => r.json().then(body => ({ ok: r.ok, body })))
      .then(({ ok, body }) => {
        if (!ok) { setSaveError(body.error ?? "Couldn't save"); return }
        setEditing(null)
        load()
      })
      .catch(() => setSaveError("Network error"))
      .finally(() => setSaving(false))
  }

  const setEnabled = (c: NotificationChannel, enabled: boolean) => {
    setData(d => d && { ...d, channels: d.channels.map(x => x.id === c.id ? { ...x, enabled } : x) })
    fetch(`/api/notifications/channels/${c.id}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled }),
    }).finally(load)
  }

  const remove = async (c: NotificationChannel) => {
    const ok = await confirm({
      title: `Delete “${c.name}”?`,
      detail: "Notifications stop going there. What it was already sent stays in the log.",
      confirmLabel: "Delete channel",
    })
    if (!ok) return
    fetch(`/api/notifications/channels/${c.id}`, { method: "DELETE" }).finally(load)
  }

  const sendTest = (c: NotificationChannel) => {
    setTests(t => ({ ...t, [c.id]: { sending: true } }))
    fetch(`/api/notifications/channels/${c.id}/test`, { method: "POST" })
      .then(r => r.json())
      .then(body => setTests(t => ({ ...t, [c.id]: { sending: false, ok: body.ok, error: body.error ?? null, at: new Date().toISOString() } })))
      .catch(() => setTests(t => ({ ...t, [c.id]: { sending: false, ok: false, error: "Network error", at: new Date().toISOString() } })))
  }

  if (loadError && !data) return <div className="ntf-tab"><div className="cfg-banner cfg-banner-error">{loadError}</div></div>
  if (!data) return <div className="ntf-tab"><p className="ntf-tab-muted">Loading…</p></div>

  return (
    <div className="ntf-tab">
      <p className="ntf-tab-intro">
        Where notifications go. Every notification is kept in the log under the bell; each channel below
        also gets the ones at or above its minimum severity. Temperature limits and the address used for
        links are under Config › Notifications.
      </p>

      <div className="cfg-section">
        <h3 className="cfg-section-title">
          Channels
          {!editing && !choosingType && (
            <button className="icon-btn cfg-rescan-btn" onClick={() => setChoosingType(true)}>
              <IconPlus size={11} /> Add channel
            </button>
          )}
        </h3>

        {data.channels.length === 0 && !editing && !choosingType && (
          <p className="ntf-tab-muted">
            No channels yet: notifications are only kept in the log. Add one to have them sent to your phone,
            your inbox or a program of your own.
          </p>
        )}

        {data.channels.map(c => editing?.id === c.id
          ? <ChannelForm key={c.id} editing={editing} data={data} channel={c} saving={saving} error={saveError}
              onChange={draft => setEditing(e => e && { ...e, draft })} onSave={save} onCancel={cancelEdit} />
          : (
            <ChannelRow key={c.id} channel={c} data={data} test={tests[c.id]} disabled={editing !== null}
              onEnabled={v => setEnabled(c, v)} onTest={() => sendTest(c)}
              onEdit={() => startEdit(c.id, draftFrom(c))} onDelete={() => remove(c)} />
          ))}

        {choosingType && (
          <div className="ntf-type-choice">
            <div className="ntf-type-choice-title">What kind of channel?</div>
            {(["webhook", "email", "script", "log"] as ChannelType[]).map(t => (
              <button key={t} className="ntf-type-btn" onClick={() => startEdit(null, newDraft(t))}>
                <span className="ntf-type-name">{TYPE_LABELS[t]}</span>
                <span className="ntf-type-help">{TYPE_HELP[t]}</span>
              </button>
            ))}
            <button className="tinted-btn tinted-btn-sm" onClick={() => setChoosingType(false)}>Cancel</button>
          </div>
        )}

        {editing?.id === null && (
          <ChannelForm editing={editing} data={data} saving={saving} error={saveError}
            onChange={draft => setEditing(e => e && { ...e, draft })} onSave={save} onCancel={cancelEdit} />
        )}
      </div>
    </div>
  )
}

function ChannelRow({ channel: c, data, test, disabled, onEnabled, onTest, onEdit, onDelete }: {
  channel: NotificationChannel
  data: ChannelsResponse
  test?: TestResult
  disabled: boolean
  onEnabled: (enabled: boolean) => void
  onTest: () => void
  onEdit: () => void
  onDelete: () => void
}) {
  const last = c.last_delivery
  const status = last?.status ?? "none"
  const statusTitle = last
    ? `${status === "sent" ? "Last sent" : status === "failed" ? "Last delivery failed" : "Sending"} ${new Date(last.updated_at).toLocaleString()}${last.error ? `: ${last.error}` : ""}`
    : "Nothing sent yet"
  return (
    <div className={`ntf-ch-row${c.enabled ? "" : " off"}`}>
      <div className="ntf-ch-main">
        <span className={`ntf-ch-dot ntf-ch-dot-${status}`} title={statusTitle} aria-label={statusTitle} />
        <span className="ntf-ch-name">{c.name}</span>
        <span className="ntf-ch-type">{c.type === "webhook" ? PRESET_LABELS[c.preset ?? "json"] : TYPE_LABELS[c.type]}</span>
        <span className="ntf-ch-sev" title={SEVERITY_HELP[c.min_severity]}>
          {SEVERITY_LABELS[c.min_severity]}{c.min_severity !== "critical" ? " and up" : " only"}
          {c.kinds !== null && ` · ${c.kinds.length} kind${c.kinds.length === 1 ? "" : "s"}`}
        </span>
        <div className="ntf-ch-actions">
          <label className="ntf-ch-toggle" title={c.enabled ? "On — click to pause this channel" : "Paused — click to turn on"}>
            <input type="checkbox" className="cfg-ctl-bool" checked={c.enabled} disabled={disabled} onChange={e => onEnabled(e.target.checked)} />
          </label>
          <button className="tinted-btn tinted-btn-sm tint-cy" onClick={onTest} disabled={test?.sending === true}>
            <IconSend size={11} /> {test?.sending ? "Sending…" : "Send test"}
          </button>
          <button className="icon-btn" onClick={onEdit} disabled={disabled} title="Edit"><IconPencil size={13} /></button>
          <button className="icon-btn ntf-ch-delete" onClick={onDelete} disabled={disabled} title="Delete"><IconTrash size={13} /></button>
        </div>
      </div>
      <div className="ntf-ch-summary">{summary(c, data)}</div>
      {test && !test.sending && (
        <div className={`ntf-ch-test ${test.ok ? "ok" : "fail"}`}>
          {test.ok ? "Test sent — check that it arrived." : `Test failed: ${test.error}`} <AsOf at={test.at} />
        </div>
      )}
      {!test && last?.status === "failed" && (
        <div className="ntf-ch-test fail">Last delivery failed: {last.error} <AsOf at={last.updated_at} /></div>
      )}
    </div>
  )
}

function Row({ label, description, tip, children }: { label: string; description?: string; tip?: string; children: React.ReactNode }) {
  return (
    <div className="cfg-prop-row">
      <div className="cfg-prop-left">
        <label className="cfg-prop-label">
          <span className="cfg-prop-name">{label}</span>
          {tip && <HoverReveal text={tip}><IconInfoCircle size={12} className="cfg-tooltip-icon" /></HoverReveal>}
        </label>
        {description && <span className="cfg-prop-description">{description}</span>}
      </div>
      <div className="cfg-prop-control">{children}</div>
    </div>
  )
}

function SecretInput({ value, isSet, cleared, onChange, onClear, placeholder }: {
  value: string; isSet: boolean; cleared: boolean
  onChange: (v: string) => void; onClear: (v: boolean) => void; placeholder?: string
}) {
  return (
    <div className="ntf-secret">
      <input
        className="cfg-ctl-str"
        type="password"
        autoComplete="new-password"
        value={value}
        placeholder={isSet && !cleared ? "Saved — type to replace" : placeholder}
        onChange={e => { onChange(e.target.value); if (e.target.value) onClear(false) }}
      />
      {isSet && !value && (
        <label className="ntf-secret-clear">
          <input type="checkbox" className="cfg-ctl-bool" checked={cleared} onChange={e => onClear(e.target.checked)} /> Remove
        </label>
      )}
    </div>
  )
}

function ChannelForm({ editing, data, channel, saving, error, onChange, onSave, onCancel }: {
  editing: { id: string | null; draft: Draft }
  data: ChannelsResponse
  channel?: NotificationChannel
  saving: boolean
  error: string | null
  onChange: (d: Draft) => void
  onSave: () => void
  onCancel: () => void
}) {
  const d = editing.draft
  const set = <K extends keyof Draft>(key: K, value: Draft[K]) => onChange({ ...d, [key]: value })
  const kinds = Object.entries(data.kinds)
  const toggleKind = (k: string, on: boolean) => {
    const current = d.kinds ?? kinds.map(([key]) => key)
    const next = on ? [...current, k] : current.filter(x => x !== k)
    set("kinds", next)
  }
  return (
    <div className="ntf-form">
      <div className="ntf-form-title">{editing.id === null ? `New ${TYPE_LABELS[d.type].toLowerCase()} channel` : `Edit ${channel?.name}`}</div>

      <Row label="Name" description="How this channel is named here and in the log.">
        <input className="cfg-ctl-str" value={d.name} onChange={e => set("name", e.target.value)} maxLength={60} />
      </Row>

      {d.type === "webhook" && <>
        <Row label="Service" description="Where it posts.">
          <select className="cfg-ctl-enum" value={d.preset} onChange={e => set("preset", e.target.value as Draft["preset"])}>
            <option value="ntfy">ntfy</option>
            <option value="gotify">Gotify</option>
            <option value="json">JSON webhook</option>
          </select>
        </Row>
        <Row
          label={d.preset === "ntfy" ? "Topic address" : d.preset === "gotify" ? "Server address" : "URL"}
          description={d.preset === "ntfy" ? "The topic's full address, e.g. https://ntfy.sh/your-topic."
            : d.preset === "gotify" ? "Your Gotify server, e.g. https://gotify.example.com."
            : "Gets each notification as a JSON POST."}
          tip={d.preset === "ntfy"
            ? "On the public ntfy.sh server anyone who knows a topic can read it, and messages name drive models and serials. Use a long random topic, or your own ntfy server."
            : d.preset === "json" ? "The body is the notification as GET /api/notifications gives it, plus text (the message as plain text) and link." : undefined}
        >
          <input className="cfg-ctl-str ntf-wide" value={d.url} onChange={e => set("url", e.target.value)}
            placeholder={d.preset === "ntfy" ? "https://ntfy.sh/…" : "https://…"} />
        </Row>
        <Row
          label={d.preset === "gotify" ? "App token" : "Access token"}
          description={d.preset === "gotify" ? "The application token Gotify gave you." : "Only if the server needs one."}
          tip={d.preset === "gotify" ? "Sent as X-Gotify-Key." : "Sent as Authorization: Bearer."}
        >
          <SecretInput value={d.token} isSet={channel?.token?.set ?? false} cleared={d.clear_token}
            onChange={v => set("token", v)} onClear={v => set("clear_token", v)} />
        </Row>
      </>}

      {d.type === "email" && <>
        <Row label="To" description="One or more addresses, separated by commas.">
          <input className="cfg-ctl-str ntf-wide" value={d.to} onChange={e => set("to", e.target.value)} placeholder="you@example.com" />
        </Row>
        <Row label="Send through" description={d.mode === "sendmail" ? `This machine's mail system: ${data.sendmail_command ?? "no command set"}.` : "A mail server, directly."}
          tip="This machine's mail system needs one installed (postfix, msmtp, nullmailer, dma); it then decides where mail goes, local mail to root included. Its command is set in the config file only.">
          <select className="cfg-ctl-enum" value={d.mode} onChange={e => set("mode", e.target.value as Draft["mode"])}>
            <option value="smtp">Mail server (SMTP)</option>
            <option value="sendmail">This machine's mail system</option>
          </select>
        </Row>
        {d.mode === "smtp" && <>
          <Row label="Server" description="Host name and port.">
            <div className="ntf-host-port">
              <input className="cfg-ctl-str" value={d.smtp_host} onChange={e => set("smtp_host", e.target.value)} placeholder="smtp.example.com" />
              <input className="cfg-ctl-num" type="number" value={d.smtp_port} onChange={e => set("smtp_port", e.target.value)} min={1} max={65535} />
            </div>
          </Row>
          <Row label="Encryption" description="STARTTLS for port 587, TLS for 465."
            tip="None sends your password unencrypted: only for a server on this machine or your own network.">
            <select className="cfg-ctl-enum" value={d.smtp_security} onChange={e => set("smtp_security", e.target.value as Draft["smtp_security"])}>
              <option value="starttls">STARTTLS</option>
              <option value="tls">TLS</option>
              <option value="none">None</option>
            </select>
          </Row>
          <Row label="Username" description="Leave empty if the server doesn't need a login.">
            <input className="cfg-ctl-str" value={d.smtp_username} onChange={e => set("smtp_username", e.target.value)} autoComplete="off" />
          </Row>
          <Row label="Password" description="For Gmail and similar, an app password, not your account's."
            tip="Stored on this machine in DriveCheck's data folder, readable only by the backend's user. Never shown again here.">
            <SecretInput value={d.smtp_password} isSet={channel?.smtp_password?.set ?? false} cleared={d.clear_smtp_password}
              onChange={v => set("smtp_password", v)} onClear={v => set("clear_smtp_password", v)} />
          </Row>
        </>}
        <Row label="From" description="Empty: drivecheck@ this machine's name.">
          <input className="cfg-ctl-str" value={d.from} onChange={e => set("from", e.target.value)} placeholder="drivecheck@…" />
        </Row>
      </>}

      {d.type === "script" && (
        <Row label="Script" description={data.script_command ?? "Not set: add notifications.script_command to the config file."}
          tip="Set in the config file only, never here: it runs as the backend's user, often root. It gets the notification as JSON on stdin, and DRIVECHECK_SEVERITY, DRIVECHECK_KIND, DRIVECHECK_TITLE and DRIVECHECK_DRIVE in its environment.">
          <span className="ntf-tab-muted">{data.script_command ? "" : "No script set"}</span>
        </Row>
      )}

      {d.type === "log" && (
        <Row label="System log" description="Read it with journalctl -t drivecheck (add -p warning for warnings and up).">
          <span />
        </Row>
      )}

      <Row label="Minimum severity" description={SEVERITY_HELP[d.min_severity]}>
        <select className="cfg-ctl-enum" value={d.min_severity} onChange={e => set("min_severity", e.target.value as Severity)}>
          {SEVERITY_ORDER.map(s => <option key={s} value={s}>{SEVERITY_LABELS[s]}{s !== "critical" ? " and up" : " only"}</option>)}
        </select>
      </Row>

      <Row label="Events" description={d.kinds === null ? "Every kind of event." : `${d.kinds.length} of ${kinds.length} kinds.`}>
        <div className="ntf-kinds">
          <label className="ntf-kind">
            <input type="checkbox" className="cfg-ctl-bool" checked={d.kinds === null} onChange={e => set("kinds", e.target.checked ? null : kinds.map(([k]) => k))} />
            All
          </label>
          {d.kinds !== null && kinds.map(([k, label]) => (
            <label key={k} className="ntf-kind">
              <input type="checkbox" className="cfg-ctl-bool" checked={d.kinds!.includes(k)} onChange={e => toggleKind(k, e.target.checked)} />
              {label}
            </label>
          ))}
        </div>
      </Row>

      {error && <div className="cfg-banner cfg-banner-error">{error}</div>}
      <div className="ntf-form-actions">
        <button className="tinted-btn tint-cy" onClick={onSave} disabled={saving || !d.name.trim()}>
          {saving ? "Saving…" : editing.id === null ? "Add channel" : "Save"}
        </button>
        <button className="tinted-btn" onClick={onCancel} disabled={saving}>Cancel</button>
        {editing.id === null && <span className="ntf-tab-muted">Then use Send test to check it works.</span>}
      </div>
    </div>
  )
}
