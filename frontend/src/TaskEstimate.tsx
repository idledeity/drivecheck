import { IconClock, IconInfoCircle } from "@tabler/icons-react"
import type { Drive } from "./types"
import HoverReveal from "./HoverReveal"
import { useNow } from "./useNow"
import { estimateDetails, estimateSummary, type DriveEstimate } from "./taskEstimate"

interface Props {
  estimates: DriveEstimate[]
  drives: Drive[]
  /** True while the estimates are for earlier settings than the form shows. */
  stale: boolean
  /** A last line for the (i), e.g. where each step's time shows. */
  footer?: string
}

/** The Run Task form's "Takes about 10h 20m · done around Tue 04:10" line,
 *  with what it was worked out from behind the (i). */
export default function TaskEstimate({ estimates, drives, stale, footer }: Props) {
  const now = useNow()
  const summary = estimateSummary(estimates, now)
  if (summary === null) return null
  const name = (guid: string) => {
    const drive = drives.find(d => d.guid === guid)
    return drive ? `${drive.label ?? drive.model ?? drive.device} (${drive.device})` : "Unknown drive"
  }
  return (
    <div className={`rt-estimate${stale ? " stale" : ""}`} aria-label="Time estimate" aria-busy={stale}>
      <IconClock size={13} className="rt-estimate-icon" aria-hidden="true" />
      <span>{summary}</span>
      <HoverReveal text={estimateDetails(estimates, name, footer)}>
        <IconInfoCircle size={12} className="cfg-tooltip-icon" aria-label="About this estimate" />
      </HoverReveal>
    </div>
  )
}
