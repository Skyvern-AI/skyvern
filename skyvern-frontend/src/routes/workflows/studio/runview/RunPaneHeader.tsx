import { useCallback, useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  type RunPaneView,
  useRunPaneViewStore,
} from "@/store/useRunPaneViewStore";

import { cn } from "@/util/utils";

import { useWorkflowRunWithWorkflowQuery } from "../../hooks/useWorkflowRunWithWorkflowQuery";
import { PaneHeaderDivider } from "../PaneHeaderDivider";
import { toReadableSearch } from "../panes";
import { useStudioInspectedRun } from "../useStudioInspectedRun";
import { useStudioPanes } from "../useStudioPanes";

const RUN_PANE_TABS: Array<{ view: RunPaneView; label: string }> = [
  { view: "timeline", label: "Overview" },
  { view: "inputs", label: "Inputs" },
  { view: "outputs", label: "Outputs" },
  { view: "api", label: "API & webhooks" },
];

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
  return { ref: setEl, edges };
}

/**
 * The Run pane's one tabset (Overview / Inputs / Outputs / API & webhooks).
 * The selected view lives in useRunPaneViewStore; RunView renders the body.
 * A pane too narrow for every label scrolls the tabset rather than clipping it,
 * and fades the edge that hides more tabs.
 */
export function RunPaneViewToggles() {
  const { runId } = useStudioInspectedRun();
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery({
    workflowRunId: runId,
  });
  const view = useRunPaneViewStore((s) => s.view);
  const setView = useRunPaneViewStore((s) => s.setView);
  const location = useLocation();
  const navigate = useNavigate();
  const { openPane, resolveLivePanes } = useStudioPanes();
  const { ref: tabsListRef, edges } = useScrollEdges();
  const selectView = useCallback(
    (nextView: RunPaneView) => {
      setView(nextView);
      const next = new URLSearchParams(location.search);
      next.set("view", nextView);
      if (!resolveLivePanes().includes("overview")) openPane("overview");
      navigate({ search: toReadableSearch(next) }, { replace: true });
    },
    [location.search, navigate, openPane, resolveLivePanes, setView],
  );

  if (!workflowRun) {
    return null;
  }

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
          {RUN_PANE_TABS.map((tab) => (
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
