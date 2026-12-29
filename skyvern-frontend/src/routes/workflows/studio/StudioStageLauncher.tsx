import { useState } from "react";
import { ChevronDownIcon } from "@radix-ui/react-icons";

import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";

import { ControlTooltip } from "./ControlTooltip";
import { PastRunsList } from "./PastRunsList";
import { paneMeta, railLabel } from "./paneMeta";
import { WORKFLOW_AUTHORING_PANES, type StudioPaneId } from "./panes";
import { useStudioAvailablePaneIds, useStudioPanes } from "./useStudioPanes";
import { useStudioWorkflowDeletedAt } from "./StudioShellContext";

/**
 * Zero-panes stage: every pane stays one labeled click away instead of the
 * stage dead-ending. Ember/Editor/Browser open their pane; the "Past Runs"
 * tile opens the run selector (picking a run opens the run pane), mirroring the
 * rail tab.
 */
export function StudioStageLauncher() {
  const { openPane } = useStudioPanes();
  const paneIds = useStudioAvailablePaneIds();
  const workflowDeleted = useStudioWorkflowDeletedAt() !== null;
  const clearBrowserActivity = useStudioBrowserStore((s) => s.clearActivity);
  const computer = useStudioBrowserStore((s) => s.showsComputer);
  const [runsSelectorOpen, setRunsSelectorOpen] = useState(false);

  const open = (id: StudioPaneId) => {
    if (id === "browser") {
      clearBrowserActivity();
    }
    openPane(id);
  };

  const onSelectRun = () => {
    openPane("overview");
    setRunsSelectorOpen(false);
  };

  return (
    <div className="flex flex-1 items-center justify-center">
      <div className="flex max-w-md flex-col items-center gap-4 text-center">
        <p className="text-sm text-muted-foreground">
          All panes are closed. Open one to keep working:
        </p>
        <div className="flex flex-wrap items-center justify-center gap-2">
          {paneIds.map((id) => {
            const { icon: Icon } = paneMeta(id, computer);
            const label = railLabel(id, undefined, computer);
            const blockedByDeletion =
              workflowDeleted && WORKFLOW_AUTHORING_PANES.includes(id);
            const tile = (
              <Button
                key={id}
                type="button"
                variant="secondary"
                size="sm"
                disabled={blockedByDeletion}
                onClick={id === "overview" ? undefined : () => open(id)}
                className="gap-2"
              >
                <Icon className="size-4" aria-hidden />
                {label}
                {/* Three tiles open a pane; this one opens a menu. Without the
                    chevron all four look like the same kind of control. */}
                {id === "overview" ? (
                  <ChevronDownIcon
                    className="size-3.5 opacity-60"
                    aria-hidden
                  />
                ) : null}
                {/* The tooltip isn't exposed on a disabled control in browse
                    mode; keep the reason readable there. */}
                {blockedByDeletion ? (
                  <span className="sr-only">(source agent deleted)</span>
                ) : null}
              </Button>
            );

            // The run pane's tile opens the selector; picking a run opens the
            // pane (mirrors the rail tab).
            if (id === "overview") {
              return (
                <Popover
                  key={id}
                  open={runsSelectorOpen}
                  onOpenChange={setRunsSelectorOpen}
                >
                  <PopoverTrigger asChild>{tile}</PopoverTrigger>
                  <PopoverContent
                    align="center"
                    sideOffset={8}
                    className="w-[22rem] p-0"
                  >
                    <PastRunsList
                      open={runsSelectorOpen}
                      onSelect={onSelectRun}
                    />
                  </PopoverContent>
                </Popover>
              );
            }

            // Labelled tiles are self-describing; only a disabled tile
            // tooltips (its reason).
            if (!blockedByDeletion) {
              return tile;
            }
            return (
              <ControlTooltip key={id} content="Source agent deleted" blocked>
                {tile}
              </ControlTooltip>
            );
          })}
        </div>
      </div>
    </div>
  );
}
