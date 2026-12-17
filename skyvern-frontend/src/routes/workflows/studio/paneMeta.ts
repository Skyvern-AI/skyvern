import { type ComponentType } from "react";
import {
  ChatBubbleIcon,
  DesktopIcon,
  GlobeIcon,
  LightningBoltIcon,
  ReaderIcon,
  Share1Icon,
} from "@radix-ui/react-icons";

import { type StudioPaneId } from "./panes";

export const STUDIO_PANE_META: Record<
  StudioPaneId,
  { label: string; icon: ComponentType<{ className?: string }> }
> = {
  ember: { label: "Ember", icon: ChatBubbleIcon },
  editor: { label: "Editor", icon: Share1Icon },
  browser: { label: "Browser", icon: GlobeIcon },
  // The internal "overview" pane is displayed as "Run" in Studio.
  overview: { label: "Overview", icon: ReaderIcon },
  triggers: { label: "Triggers", icon: LightningBoltIcon },
};

// The browser pane shows a whole machine when the agent has a Computer use block.
const COMPUTER_PANE_META = { label: "Computer", icon: DesktopIcon };

export function paneMeta(
  id: StudioPaneId,
  computer = false,
): { label: string; icon: ComponentType<{ className?: string }> } {
  return id === "browser" && computer
    ? COMPUTER_PANE_META
    : STUDIO_PANE_META[id];
}

export function paneLabel(id: StudioPaneId, computer = false): string {
  return id === "overview" ? "Run" : paneMeta(id, computer).label;
}

// Stable names keep the run pane's region and controls as "Run" across run switches.
export function paneAccessibleName(id: StudioPaneId, computer = false): string {
  return paneLabel(id, computer);
}

// The rail control / stage-launcher tile label. The inspected run's primary
// control uses its FULL id ("View Run: wr_55380…" — the top bar is where people
// read and copy run ids, so no truncation), while empty-state surfaces that
// cannot open a run yet read "Past Runs". Every other control matches its
// pane's accessible name.
export function railLabel(
  id: StudioPaneId,
  runId?: string | null,
  computer = false,
): string {
  if (id === "overview") {
    return runId ? `View Run: ${runId}` : "Past Runs";
  }
  return paneAccessibleName(id, computer);
}
