import { useState } from "react"
import type { Drive } from "./types"
import CollapseToggle from "./CollapseToggle"
import HealthTab from "./HealthTab"
import InfoTab from "./InfoTab"
import SummaryTab, { AllDrivesTab } from "./SummaryTab"
import ReportTab from "./ReportTab"
import TasksTab from "./TasksTab"
import { useJobs } from "./jobsContext"
import "./WorkspacePanel.css"

type Tab = "summary" | "all" | "health" | "info" | "tasks" | "report"

const TABS: { id: Tab; label: string }[] = [
  { id: "summary", label: "Summary" },
  { id: "all",     label: "All Drives" },
  { id: "health",  label: "Health"  },
  { id: "info",    label: "Drive Info" },
  { id: "tasks",   label: "Tasks"   },
  { id: "report",  label: "Report"  },
]

interface Props {
  drives: Drive[]
  selected: string[]
  /** Saves the bay the user typed for a drive (Drive Info). */
  onSetBay?: (guid: string, bay: string | null) => void
}

export default function WorkspacePanel({ drives, selected, onSetBay }: Props) {
  const [tab, setTab]           = useState<Tab>("summary")
  // Shown on the Tasks tab too, so it's visible while Tasks is closed.
  const { unseen } = useJobs()
  const [expanded, setExpanded] = useState(true)

  return (
    <div className="ws-panel">
      <div className="ws-toggle-row">
        <CollapseToggle
          collapsed={!expanded}
          onToggle={() => setExpanded(e => !e)}
          orientation="vertical"
          expandLabel="Expand workspace panel"
          collapseLabel="Collapse workspace panel"
        />
      </div>
      {expanded && (
        <>
          <div className="ws-header">
            <nav className="ws-tabs">
              {TABS.map(t => (
                <button
                  key={t.id}
                  className={`ws-tab${tab === t.id ? " active" : ""}`}
                  onClick={() => setTab(t.id)}
                >
                  {t.label}
                  {t.id === "tasks" && unseen.length > 0 && (
                    <span className="new-count" title={`${unseen.length} finished job${unseen.length === 1 ? "" : "s"} you haven't seen`}>{unseen.length}</span>
                  )}
                </button>
              ))}
            </nav>
          </div>
          <div className="ws-body">
            {tab === "summary" && <SummaryTab drives={drives} selectedGuids={selected} />}
            {tab === "all"     && <AllDrivesTab drives={drives} selectedGuids={selected} />}
            {tab === "health" && <HealthTab drives={drives} selectedGuids={selected} />}
            {tab === "tasks"  && <TasksTab drives={drives} selected={selected} />}
            {tab === "report" && <ReportTab drives={drives} selectedGuids={selected} />}
            {tab === "info"   && <InfoTab drives={drives} selectedGuids={selected} onSetBay={onSetBay} />}
          </div>
        </>
      )}
    </div>
  )
}

export function StubTab({ label, note }: { label: string; note: string }) {
  return (
    <div className="ws-stub">
      <h2 className="ws-stub-label">{label}</h2>
      <span className="ws-stub-note">{note}</span>
    </div>
  )
}
