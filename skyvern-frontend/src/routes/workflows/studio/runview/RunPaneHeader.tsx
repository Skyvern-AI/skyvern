import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  type RunPaneView,
  useRunPaneViewStore,
} from "@/store/useRunPaneViewStore";

import { cn } from "@/util/utils";

import { useWorkflowRunWithWorkflowQuery } from "../../hooks/useWorkflowRunWithWorkflowQuery";
import { PANE_TAB_TRIGGER_CLASS } from "../constants";
import { PaneHeaderDivider } from "../PaneHeaderDivider";
import { useStudioInspectedRun } from "../useStudioInspectedRun";
import { scrollFadeClass, useScrollEdges } from "../useScrollEdges";
import { useWorkflowPermanentId } from "../../WorkflowPermanentIdContext";
import { useSelectRunPaneView } from "./useSelectRunPaneView";

const RUN_PANE_TABS: Array<{ view: RunPaneView; label: string }> = [
  { view: "timeline", label: "Overview" },
  { view: "results", label: "Results" },
  { view: "inputs", label: "Inputs" },
  { view: "outputs", label: "Outputs" },
  { view: "api", label: "API & webhooks" },
];
// These need no loaded run: Overview has its own empty state and Results covers the workflow.
const TABS_WITHOUT_RUN: ReadonlySet<RunPaneView> = new Set([
  "timeline",
  "results",
]);

function isRunPaneTab(value: string): value is RunPaneView {
  return RUN_PANE_TABS.some((tab) => tab.view === value);
}

/**
 * The Run pane's one tabset. The selected view lives in useRunPaneViewStore; RunView renders the body.
 */
export function RunPaneViewToggles() {
  const { runId } = useStudioInspectedRun();
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
  });
  const view = useRunPaneViewStore((s) => s.view);
  const workflowPermanentId = useWorkflowPermanentId();
  const selectView = useSelectRunPaneView();
  const { ref: tabsListRef, edges } = useScrollEdges();

  if (!workflowRun && !workflowPermanentId) {
    return null;
  }
  const tabs = workflowRun
    ? RUN_PANE_TABS
    : RUN_PANE_TABS.filter((tab) => TABS_WITHOUT_RUN.has(tab.view));

  return (
    <>
      <PaneHeaderDivider />
      <Tabs
        value={view}
        onValueChange={(next) => {
          if (isRunPaneTab(next)) selectView(next);
        }}
        className="min-w-0"
      >
        <TabsList
          ref={tabsListRef}
          aria-label="Run view"
          className={cn(
            "h-7 max-w-full justify-start gap-0.5 overflow-x-auto bg-transparent p-0 [scrollbar-width:none]",
            scrollFadeClass(edges),
          )}
        >
          {tabs.map((tab) => (
            <TabsTrigger
              key={tab.view}
              value={tab.view}
              className={PANE_TAB_TRIGGER_CLASS}
            >
              {tab.label}
            </TabsTrigger>
          ))}
        </TabsList>
      </Tabs>
    </>
  );
}
