import { useCallback, useEffect, useRef, useState } from "react";

import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  type RunPaneView,
  useRunPaneViewStore,
} from "@/store/useRunPaneViewStore";

import { cn } from "@/util/utils";

import { useWorkflowRunWithWorkflowQuery } from "../../hooks/useWorkflowRunWithWorkflowQuery";
import { PaneHeaderDivider } from "../PaneHeaderDivider";
import { useStudioInspectedRun } from "../useStudioInspectedRun";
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

const FADE_LEFT =
  "[mask-image:linear-gradient(to_right,transparent,#000_2.5rem)]";
const FADE_RIGHT =
  "[mask-image:linear-gradient(to_right,#000_calc(100%-2.5rem),transparent)]";
const FADE_BOTH =
  "[mask-image:linear-gradient(to_right,transparent,#000_2.5rem,#000_calc(100%-2.5rem),transparent)]";

/** Which edges of a horizontally scrolling element hide more content. */
function useScrollEdges() {
  const [el, setEl] = useState<HTMLDivElement | null>(null);
  const [edges, setEdges] = useState({ left: false, right: false });
  useEffect(() => {
    if (!el) return;
    const measure = () => {
      const left = el.scrollLeft > 1;
      const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 1;
      setEdges((current) =>
        current.left === left && current.right === right
          ? current
          : { left, right },
      );
    };
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const observer =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(measure);
    observer?.observe(el);
    for (const child of el.children) observer?.observe(child);
    return () => {
      el.removeEventListener("scroll", measure);
      observer?.disconnect();
    };
  }, [el]);
  // Radix reattaches this ref on every render, and setting state for the same node each time loops while a run loads.
  const attached = useRef<HTMLDivElement | null>(null);
  const ref = useCallback((node: HTMLDivElement | null) => {
    if (!node || node === attached.current) return;
    attached.current = node;
    setEl(node);
  }, []);
  return { ref, edges };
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
            edges.left && edges.right
              ? FADE_BOTH
              : edges.left
                ? FADE_LEFT
                : edges.right
                  ? FADE_RIGHT
                  : null,
          )}
        >
          {tabs.map((tab) => (
            <TabsTrigger
              key={tab.view}
              value={tab.view}
              className="h-7 shrink-0 px-2 text-xs font-medium text-muted-foreground hover:text-foreground focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-offset-0 data-[state=active]:bg-slate-elevation3 data-[state=active]:text-foreground data-[state=active]:shadow-none"
            >
              {tab.label}
            </TabsTrigger>
          ))}
        </TabsList>
      </Tabs>
    </>
  );
}
