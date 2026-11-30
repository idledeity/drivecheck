import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import DriveCard from './DriveCard'
import NotificationBell from './NotificationBell'
import NotificationRow from './NotificationRow'
import NotificationsTab from './NotificationsTab'
import ConfirmProvider from './ConfirmProvider'
import { NotificationsContext, titleWithoutDrive, worstSeverity, type NotificationsContextValue } from './notificationsContext'
import { fetchJsonResponse, makeDrive, routeFetch } from './test/fixtures'
import type { AppNotification, ChannelsResponse, NotificationAlerts, NotificationChannel } from './types'

function makeNotification(overrides: Partial<AppNotification> = {}): AppNotification {
  return {
    id: 1, created_at: new Date().toISOString(), kind: 'health', severity: 'warning',
    title: 'Exos X16 …M0F215: health Degraded (62)', body: 'Health went from Aging to Degraded (score 62).',
    drive_guid: 'guid-1', key: 'health_band:guid-1', facts: {}, resolves: false, resolved_at: null,
    open: true, acked_at: null, deliveries: [], ...overrides,
  }
}

function withAlerts(ui: React.ReactElement, alerts: NotificationAlerts, ack = vi.fn(() => Promise.resolve())) {
  const value: NotificationsContextValue = { alerts, refresh: vi.fn(), ack }
  return { ack, ...render(<NotificationsContext.Provider value={value}><ConfirmProvider>{ui}</ConfirmProvider></NotificationsContext.Provider>) }
}

beforeEach(() => {
  vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
    matches: false, media: query, onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  })))
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('helpers', () => {
  it('finds the worst severity', () => {
    expect(worstSeverity([{ severity: 'notice' }, { severity: 'critical' }, { severity: 'warning' }])).toBe('critical')
    expect(worstSeverity([])).toBeNull()
  })

  it('drops the drive name from a drive event title', () => {
    expect(titleWithoutDrive(makeNotification())).toBe('health Degraded (62)')
    expect(titleWithoutDrive(makeNotification({ drive_guid: null, title: 'DriveCheck started' }))).toBe('DriveCheck started')
  })
})

describe('NotificationRow', () => {
  it('expands to the body and deliveries, and marks an unread one read', async () => {
    const onRead = vi.fn()
    render(<NotificationRow
      n={makeNotification({ deliveries: [
        { channel_id: 'c1', status: 'sent', attempts: 1, error: null, updated_at: '' },
        { channel_id: 'c2', status: 'failed', attempts: 4, error: 'connection refused', updated_at: '' },
        { channel_id: 'c3', status: 'skipped', attempts: 0, error: 'already sent at 2026-11-30 01:00 UTC; repeats are held back for 6 h', updated_at: '' },
      ] })}
      channelNames={{ c1: 'Phone' }}
      onRead={onRead}
    />)
    expect(screen.getByText('current')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { expanded: false }))
    expect(onRead).toHaveBeenCalledWith(1)
    expect(screen.getByText(/Health went from Aging/)).toBeInTheDocument()
    expect(screen.getByText('Sent to Phone')).toBeInTheDocument()
    expect(screen.getByText('c2: failed — connection refused')).toBeInTheDocument()
    expect(screen.getByText(/Not sent to c3: already sent/)).toBeInTheDocument()
  })

  it('says when nothing took it', async () => {
    render(<NotificationRow n={makeNotification({ acked_at: '2026-11-30T00:00:00+00:00' })} />)
    await userEvent.click(screen.getByRole('button'))
    expect(screen.getByText(/Not sent anywhere/)).toBeInTheDocument()
  })
})

describe('drive card alert icon', () => {
  const card = () => <DriveCard drive={makeDrive()} selected={false} onSelect={vi.fn()} onSelectToggle={vi.fn()} queuedJobs={[]} />

  it('is absent without alerts', () => {
    withAlerts(card(), { unacked: {}, drives: {} })
    expect(screen.queryByRole('img', { name: /alert/ })).toBeNull()
  })

  it('shows the worst alert, and lists them with Mark read', async () => {
    const { ack } = withAlerts(card(), { unacked: { critical: 1 }, drives: { 'guid-1': [
      makeNotification({ id: 2, severity: 'critical', title: 'Exos: SMART overall health check FAILED' }),
      makeNotification({ id: 1 }),
    ] } })
    const icon = screen.getByRole('img', { name: '2 alerts, 2 unread' })
    expect(icon).toHaveClass('dc-alert-critical')
    expect(icon).not.toHaveClass('read')
    await userEvent.click(icon)
    expect(screen.getByText('SMART overall health check FAILED')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Mark read' }))
    expect(ack).toHaveBeenCalledWith([2, 1])
  })

  it('stays, quieter, while a read condition is still current', () => {
    withAlerts(card(), { unacked: {}, drives: { 'guid-1': [makeNotification({ acked_at: '2026-11-30T00:00:00+00:00' })] } })
    expect(screen.getByRole('img', { name: '1 alert' })).toHaveClass('dc-alert-warning', 'read')
  })
})

describe('NotificationBell', () => {
  it('counts unread warnings and criticals, coloured by the worst', () => {
    withAlerts(<NotificationBell />, { unacked: { warning: 2, critical: 1, info: 5 }, drives: {} })
    const count = screen.getByText('3')
    expect(count).toHaveClass('ntf-bell-critical')
  })

  it('shows only a dot for quieter unread ones', () => {
    const { container } = withAlerts(<NotificationBell />, { unacked: { notice: 2 }, drives: {} })
    expect(container.querySelector('.ntf-bell-dot')).not.toBeNull()
    expect(container.querySelector('.ntf-bell-count')).toBeNull()
  })

  it('opens the log and marks all read', async () => {
    vi.stubGlobal('fetch', vi.fn(routeFetch({
      '/api/notifications/channels': { channels: [], kinds: {}, severities: [], script_command: null, sendmail_command: null },
      '/api/notifications?': { notifications: [makeNotification(), makeNotification({ id: 2, title: 'DriveCheck started', drive_guid: null, key: null, open: false, severity: 'info' })], unacked: {} },
    })))
    const { ack } = withAlerts(<NotificationBell />, { unacked: { warning: 1, info: 1 }, drives: {} })
    await userEvent.click(screen.getByRole('button', { name: /Notifications/ }))
    const panel = await screen.findByRole('dialog', { name: 'Notifications' })
    expect(await within(panel).findByText('DriveCheck started')).toBeInTheDocument()
    await userEvent.click(within(panel).getByRole('button', { name: 'Mark all read' }))
    expect(ack).toHaveBeenCalledWith(undefined)
  })
})

describe('NotificationsTab', () => {
  const channel = (overrides: Partial<NotificationChannel> = {}): NotificationChannel => ({
    id: 'c1', type: 'webhook', name: 'Phone', enabled: true, min_severity: 'warning', kinds: null,
    preset: 'ntfy', url: 'https://ntfy.sh/topic', token: { set: true },
    last_delivery: { status: 'failed', error: 'HTTP 403', updated_at: new Date().toISOString(), notification_id: 9 },
    ...overrides,
  })
  const response = (channels: NotificationChannel[]): ChannelsResponse => ({
    channels, kinds: { health: 'Health', task: 'Tasks' }, severities: ['info', 'notice', 'warning', 'critical'],
    script_command: null, sendmail_command: '/usr/sbin/sendmail -t -oi',
  })

  it('lists channels with their last delivery and sends a test', async () => {
    // A Response: routeFetch takes any body with an `ok` key for one.
    const test = vi.fn(() => fetchJsonResponse({ ok: true, error: null }))
    vi.stubGlobal('fetch', vi.fn(routeFetch({
      '/api/notifications/channels/c1/test': test,
      '/api/notifications/channels': response([channel()]),
    })))
    withAlerts(<NotificationsTab onDirtyChange={vi.fn()} />, { unacked: {}, drives: {} })
    expect(await screen.findByText('Phone')).toBeInTheDocument()
    expect(screen.getByText('ntfy · https://ntfy.sh/topic')).toBeInTheDocument()
    expect(screen.getByText(/Last delivery failed: HTTP 403/)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /Send test/ }))
    expect(await screen.findByText(/Test sent/)).toBeInTheDocument()
  })

  it('keeps a saved secret unless it is replaced or removed', async () => {
    const patch = vi.fn<(init?: RequestInit) => NotificationChannel>(() => channel())
    vi.stubGlobal('fetch', vi.fn(routeFetch({
      '/api/notifications/channels/c1': (init?: RequestInit) => patch(init),
      '/api/notifications/channels': response([channel()]),
    })))
    const onDirty = vi.fn()
    withAlerts(<NotificationsTab onDirtyChange={onDirty} />, { unacked: {}, drives: {} })
    await userEvent.click(await screen.findByTitle('Edit'))
    expect(screen.getByPlaceholderText('Saved — type to replace')).toBeInTheDocument()
    const name = screen.getByDisplayValue('Phone')
    await userEvent.clear(name)
    await userEvent.type(name, 'Phone 2')
    await waitFor(() => expect(onDirty).toHaveBeenLastCalledWith(true))
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(patch).toHaveBeenCalled())
    const body = JSON.parse(String(patch.mock.calls[0][0]!.body))
    expect(body.name).toBe('Phone 2')
    expect('token' in body).toBe(false)
  })

  it('adds a channel from the type choice', async () => {
    const create = vi.fn<(init?: RequestInit) => NotificationChannel>(() => channel({ id: "c2" }))
    vi.stubGlobal('fetch', vi.fn(routeFetch({
      '/api/notifications/channels': (init?: RequestInit) => init?.method === 'POST' ? create(init) : response([]),
    })))
    withAlerts(<NotificationsTab onDirtyChange={vi.fn()} />, { unacked: {}, drives: {} })
    await userEvent.click(await screen.findByRole('button', { name: /Add channel/ }))
    await userEvent.click(screen.getByRole('button', { name: /Push \/ webhook/ }))
    await userEvent.type(screen.getByPlaceholderText('https://ntfy.sh/…'), 'https://ntfy.sh/my-drives')
    await userEvent.click(screen.getByRole('button', { name: 'Add channel' }))
    await waitFor(() => expect(create).toHaveBeenCalled())
    const body = JSON.parse(String(create.mock.calls[0][0]!.body))
    expect(body).toMatchObject({ type: 'webhook', preset: 'ntfy', url: 'https://ntfy.sh/my-drives', min_severity: 'warning', kinds: null })
  })

  it('asks before deleting', async () => {
    const del = vi.fn(() => ({ deleted: 'c1' }))
    vi.stubGlobal('fetch', vi.fn(routeFetch({
      '/api/notifications/channels/c1': del,
      '/api/notifications/channels': response([channel()]),
    })))
    withAlerts(<NotificationsTab onDirtyChange={vi.fn()} />, { unacked: {}, drives: {} })
    await userEvent.click(await screen.findByTitle('Delete'))
    expect(await screen.findByText('Delete “Phone”?')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Delete channel' }))
    await waitFor(() => expect(del).toHaveBeenCalled())
  })
})
