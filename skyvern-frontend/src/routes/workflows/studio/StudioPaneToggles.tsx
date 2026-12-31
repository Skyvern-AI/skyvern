import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { ChevronDownIcon } from "@radix-ui/react-icons";

import { Status } from "@/api/types";
import { CopyButton } from "@/components/CopyButton";
import {
  iconForStatus,
  variantForStatus,
  type StatusVariant,
} from "@/components/statusVisuals";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  EMBER_ATTENTION_LABEL,
  useEmberHeaderStore,
} from "@/store/useEmberHeaderStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { cn } from "@/util/utils";

import { ControlTooltip } from "./ControlTooltip";
import { PastRunsList } from "./PastRunsList";
import { StudioPaneAttentionDot } from "./StudioPaneAttentionDot";
import { studioPanelId, studioTabId } from "./constants";
import { paneLabel, paneMeta, railLabel } from "./paneMeta";
import { WORKFLOW_AUTHORING_PANES, type StudioPaneId } from "./panes";
import { useStudioNarrow } from "./useStudioNarrow";
import { useStudioAvailablePaneIds, useStudioPanes } from "./useStudioPanes";
import { useStudioRunSignals } from "./useStudioRunSignals";
import {
  useStudioShellContext,
  useStudioWorkflowDeletedAt,
} from "./StudioShellContext";

// Terminal-only by design: finalizedRunStatus (below) only resolves once a run
// is done, so running/queued/created/paused runs render no dot at all — the
// studio surfaces "in progress" elsewhere (the run pane itself), and a dot
// with no fixed color yet would be misleading. Colors key off the same
// variantForStatus buckets StatusBadge uses, so the dot always agrees with
// the run chip.
const dotClassByVariant: Record<StatusVariant, string> = {
  success: "bg-badge-success",
  warning: "bg-badge-warning",
  destructive: "bg-badge-destructive",
  terminated: "bg-badge-terminated",
  secondary: "bg-badge-neutral",
};

function runStatusDotClass(status: Status): string {
  return dotClassByVariant[variantForStatus(status)];
}

function runStatusLabel(status: Status): string {
  return status === Status.TimedOut ? "timed out" : status;
}

// Mirrors the labels' `hidden xl:inline`: below Tailwind's xl the toggles are
// icon-only and the tooltip carries the label; with labels visible, enabled
// toggles have no tooltip (only icon-only controls tooltip) — except the run
// control's status dot, which always tooltips since its color/icon has no
// visible label anywhere in the header.
function useLabelsCollapsed(): boolean {
  const [collapsed, setCollapsed] = useState(false);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") {
      return;
    }
    const query = window.matchMedia("(min-width: 1280px)");
    const update = () => setCollapsed(!query.matches);
    update();
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  return collapsed;
}

// What the pane buttons say: every name, no run id, or icons only.
export type PaneLabelStep = "all" | "no-run-id" | "none";

/**
 * The studio's pane toggles, top-center in the top bar. Ember, Editor and
 * Browser are peer TOGGLES (multi-active — each opens or closes its pane). The
 * run pane uses a split control while a run is inspected: its labeled button
 * toggles that run's pane, the copy button inside it copies the run's link,
 * and the adjacent chevron opens the Past Runs selector. With no run to
 * inspect, the single Past Runs button opens the selector. Labels collapse to
 * icons below xl, and while a run leaves the agent's name no room, so the
 * cluster never crowds the title or the run actions.
 */
export function StudioPaneToggles({
  labels = "all",
}: {
  // The bar's data-pane-labels hides the text; this is for the tooltips that then carry it.
  labels?: PaneLabelStep;
}) {
  const { panes, togglePane, openPane } = useStudioPanes();
  const workflowDeleted = useStudioWorkflowDeletedAt() !== null;
  const { isPaneFolded } = useStudioShellContext();
  const hasUnseenBrowserActivity = useStudioBrowserStore(
    (s) => s.hasUnseenActivity,
  );
  const clearBrowserActivity = useStudioBrowserStore((s) => s.clearActivity);
  const computer = useStudioBrowserStore((s) => s.showsComputer);
  const browserName = paneLabel("browser", computer);
  const emberAttention = useEmberHeaderStore((s) => s.attention);

  const { runId, runStatus } = useStudioRunSignals();
  const labelsCollapsed = useLabelsCollapsed() || labels === "none";
  // At phone width the pane switch under the stage picks panes; only the run
  // control (it holds Past Runs) stays up here.
  const narrow = useStudioNarrow();
  const availablePaneIds = useStudioAvailablePaneIds();
  const paneIds = narrow
    ? availablePaneIds.filter((id) => id === "overview")
    : availablePaneIds;
  const [runsSelectorOpen, setRunsSelectorOpen] = useState(false);
  // The run's copy button takes no room at rest. Opening it shifts the chevron,
  // so while the pointer is on the control it never closes, and it opens only
  // from the run button (selector closed) or from its own focus.
  const [runCopyHover, setRunCopyHover] = useState(false);
  const [pointerOnRunControl, setPointerOnRunControl] = useState(false);
  // Keyboard focus may open it only after focus has moved inside the control
  // with the pointer away: focus that returns there under the pointer (Escape
  // from the selector) must not open it as the pointer leaves.
  const [runCopyFocusMayOpen, setRunCopyFocusMayOpen] = useState(true);
  const [runCopyHeld, setRunCopyHeld] = useState(false);
  const runCopyRef = useRef<HTMLSpanElement>(null);
  // Keyboard focus opens it in CSS, where React cannot see it, so whether it
  // is open is read from the DOM.
  const runCopyShown = () => (runCopyRef.current?.offsetWidth ?? 0) > 0;
  // The selector hangs from the chevron: a copy button shown as the selector
  // opens stays until focus has come back from it (onCloseAutoFocus below).
  const setSelectorOpen = (next: boolean) => {
    setRunsSelectorOpen(next);
    if (next) setRunCopyHeld(runCopyShown());
  };

  // Picking a run in the selector opens/retargets the run pane. The row's own
  // handler pushes ?wr= first; openPane then merges against the live URL, so
  // this materializes the run pane (overview) without dropping the new ?wr=.
  const onSelectRun = () => {
    openPane("overview");
    setSelectorOpen(false);
  };

  const onToggle = (id: StudioPaneId) => {
    if (id === "browser" && !panes.includes("browser")) {
      clearBrowserActivity();
    }
    // An open pane can be off screen: behind the shown pane at phone width, or
    // folded into a strip for the Doc. The control shows it; the pane's own
    // close button closes it. A closed pane can fold as it opens, so opening
    // also asks to show it.
    if (narrow || !panes.includes(id) || isPaneFolded?.(id)) openPane(id);
    else togglePane(id);
  };

  const paneBlockedByDeletion = (id: StudioPaneId) =>
    workflowDeleted && WORKFLOW_AUTHORING_PANES.includes(id);

  type StudioControlId = StudioPaneId | "past-runs" | "copy-run-link";
  // Visual order, which is also the arrow-key order: run toggle, copy link,
  // selector chevron.
  const controlIds: StudioControlId[] = paneIds.flatMap((id) =>
    id === "overview" && runId ? [id, "copy-run-link", "past-runs"] : [id],
  );

  // Roving tabindex (WAI-ARIA toolbar): the cluster is one tab stop; arrow
  // keys move focus across the enabled toggles, Enter/Space toggles/opens.
  const [focusedId, setFocusedId] = useState<StudioControlId>(paneIds[0]!);
  const enabledIds = controlIds.filter(
    (id) =>
      id === "past-runs" ||
      id === "copy-run-link" ||
      !paneBlockedByDeletion(id),
  );
  const tabStopId = enabledIds.includes(focusedId) ? focusedId : enabledIds[0];
  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    const keys = ["ArrowRight", "ArrowLeft", "Home", "End"];
    if (!keys.includes(event.key) || enabledIds.length === 0) {
      return;
    }
    event.preventDefault();
    const current = Math.max(
      0,
      enabledIds.indexOf(tabStopId ?? enabledIds[0]!),
    );
    const nextIndex =
      event.key === "ArrowRight"
        ? (current + 1) % enabledIds.length
        : event.key === "ArrowLeft"
          ? (current - 1 + enabledIds.length) % enabledIds.length
          : event.key === "Home"
            ? 0
            : enabledIds.length - 1;
    const next = enabledIds[nextIndex]!;
    setFocusedId(next);
    document.getElementById(studioTabId(next))?.focus();
  };

  if (paneIds.length === 0) return null;
  return (
    <nav
      aria-label="Studio panes"
      data-tour="studio-pane-toggles"
      className="flex shrink-0 items-center gap-1.5"
      onKeyDown={onKeyDown}
    >
      {paneIds.map((id) => {
        const { icon: Icon } = paneMeta(id, computer);
        // The top-bar run control names the inspected run; it falls back to
        // "Past Runs" when there is no URL-addressed run.
        const label = railLabel(id, runId, computer);
        const open = panes.includes(id);
        const blockedByDeletion = paneBlockedByDeletion(id);
        const isRunControl = id === "overview";
        const disabled = blockedByDeletion;
        const folded = open && Boolean(isPaneFolded?.(id));
        const showActivityDot =
          id === "browser" && hasUnseenBrowserActivity && (!open || folded);
        // Shown even with the pane open: the request can still be off-screen behind other panes.
        const awaiting = id === "ember" ? emberAttention : null;
        const showRunStatusDot = isRunControl && Boolean(runStatus);
        const ariaLabel = showActivityDot
          ? `${browserName}, new activity`
          : awaiting
            ? `Ember, ${EMBER_ATTENTION_LABEL[awaiting]}`
            : isRunControl && runStatus
              ? `${label}, ${runStatusLabel(runStatus)}`
              : label;
        const iconAndDot = (
          <>
            <Icon className="size-3.5" aria-hidden />
            <span className="hidden group-data-[pane-labels=none]/bar:hidden xl:inline">
              {isRunControl && runId ? (
                <>
                  View Run
                  <span className="group-data-[pane-labels=no-run-id]/bar:hidden">
                    : {runId}
                  </span>
                </>
              ) : (
                label
              )}
            </span>
            {showActivityDot ? (
              <StudioPaneAttentionDot
                tone="activity"
                title={`New ${browserName.toLowerCase()} activity`}
              />
            ) : awaiting ? (
              <StudioPaneAttentionDot
                tone="waiting"
                title={`Ember, ${EMBER_ATTENTION_LABEL[awaiting]}`}
              />
            ) : showRunStatusDot && runStatus ? (
              <span
                aria-hidden
                className={cn(
                  "absolute -right-1 -top-1 flex size-3.5 items-center justify-center rounded-full text-foreground",
                  runStatusDotClass(runStatus),
                )}
              >
                {iconForStatus(runStatus, "size-2.5")}
              </span>
            ) : null}
          </>
        );
        const buttonClassName = cn(
          "relative inline-flex h-8 items-center gap-1.5 rounded-md px-3 text-xs font-medium transition-colors",
          "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
          open
            ? "bg-accent text-foreground"
            : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
          disabled && "pointer-events-none opacity-50",
        );

        if (isRunControl) {
          const runButton = (
            <button
              id={studioTabId(id)}
              type="button"
              aria-pressed={open}
              {...(runId
                ? {
                    "aria-expanded": open,
                    "aria-controls": studioPanelId(id),
                  }
                : {})}
              aria-label={ariaLabel}
              tabIndex={id === tabStopId ? 0 : -1}
              onFocus={() => setFocusedId(id)}
              onClick={runId ? () => onToggle(id) : undefined}
              onMouseEnter={
                runId
                  ? () => {
                      if (!runsSelectorOpen) setRunCopyHover(true);
                    }
                  : undefined
              }
              className={cn(buttonClassName, runId && "rounded-r-none pr-2")}
            >
              {iconAndDot}
            </button>
          );
          const selectorTrigger = runId ? (
            <PopoverTrigger asChild>
              <button
                id={studioTabId("past-runs")}
                type="button"
                aria-label="Past Runs"
                tabIndex={"past-runs" === tabStopId ? 0 : -1}
                onFocus={() => setFocusedId("past-runs")}
                className={cn(
                  "inline-flex h-8 w-7 items-center justify-center rounded-l-none rounded-r-md border-l border-border/60 transition-colors",
                  "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  open || runsSelectorOpen
                    ? "bg-accent text-foreground"
                    : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
                )}
              >
                <ChevronDownIcon className="size-3.5" aria-hidden />
              </button>
            </PopoverTrigger>
          ) : (
            <PopoverTrigger asChild>{runButton}</PopoverTrigger>
          );
          const tip = runId
            ? `View Run: ${runId}${
                runStatus ? ` · ${runStatusLabel(runStatus)}` : ""
              }`
            : runStatus
              ? `${label} · ${runStatusLabel(runStatus)}`
              : label;
          const runTip =
            labels !== "all" || labelsCollapsed || showRunStatusDot
              ? tip
              : null;
          const selectorTip = runId
            ? "Past Runs"
            : labelsCollapsed
              ? tip
              : null;
          return (
            <Popover
              key={id}
              open={runsSelectorOpen}
              onOpenChange={setSelectorOpen}
            >
              <span
                className="group/runctl inline-flex items-center"
                onMouseEnter={() => {
                  setPointerOnRunControl(true);
                  setRunCopyFocusMayOpen(false);
                  if (runCopyShown()) setRunCopyHover(true);
                }}
                onMouseLeave={() => {
                  setPointerOnRunControl(false);
                  setRunCopyHover(false);
                  setRunCopyFocusMayOpen(runCopyShown());
                }}
                onFocus={() => {
                  if (!pointerOnRunControl) setRunCopyFocusMayOpen(true);
                }}
              >
                {runId ? (
                  <Tooltip disableHoverableContent={!runTip}>
                    <TooltipTrigger asChild>{runButton}</TooltipTrigger>
                    {runTip ? (
                      <TooltipContent side="bottom">{runTip}</TooltipContent>
                    ) : null}
                  </Tooltip>
                ) : null}
                {/* Sibling, not a child of the toggle: a button may not
                    contain interactive content, and nesting it also made it a
                    tab stop the roving tabindex above could not control. It
                    takes the toggle's fill, so it reads as part of that button.
                    Copies the canonical /runs/:runId link, not the raw id. */}
                {runId ? (
                  <span
                    ref={runCopyRef}
                    data-run-copy
                    className={cn(
                      // Clip, not hidden: focus cannot scroll a clip box.
                      "inline-flex w-0 shrink-0 overflow-clip transition-[width] motion-reduce:transition-none",
                      runCopyFocusMayOpen &&
                        "group-has-[:focus-visible]/runctl:w-7",
                      (runCopyHover || runCopyHeld) && "w-7",
                    )}
                  >
                    <CopyButton
                      value={() => `${window.location.origin}/runs/${runId}`}
                      ariaLabel="Copy run link"
                      id={studioTabId("copy-run-link")}
                      tabIndex={"copy-run-link" === tabStopId ? 0 : -1}
                      onFocus={() => {
                        setFocusedId("copy-run-link");
                        if (pointerOnRunControl) setRunCopyHover(true);
                      }}
                      className={cn(
                        // The wrapper clips, so the focus ring draws inside.
                        "h-8 w-7 shrink-0 rounded-none p-0 focus-visible:ring-inset",
                        open
                          ? "bg-accent text-foreground hover:bg-accent hover:text-foreground"
                          : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
                      )}
                    />
                  </span>
                ) : null}
                <Tooltip disableHoverableContent={!selectorTip}>
                  <TooltipTrigger asChild>{selectorTrigger}</TooltipTrigger>
                  {selectorTip ? (
                    <TooltipContent side="bottom">{selectorTip}</TooltipContent>
                  ) : null}
                </Tooltip>
              </span>
              <PopoverContent
                align={runId ? "end" : "start"}
                sideOffset={8}
                className="w-[22rem] p-0"
                onCloseAutoFocus={() => setRunCopyHeld(false)}
              >
                <PastRunsList open={runsSelectorOpen} onSelect={onSelectRun} />
              </PopoverContent>
            </Popover>
          );
        }

        const tip = blockedByDeletion
          ? "Source agent deleted"
          : `${folded ? "Show" : open ? "Close" : "Open"} ${label}`;
        const button = (
          <button
            key={id}
            id={studioTabId(id)}
            type="button"
            aria-pressed={open}
            aria-expanded={open}
            aria-controls={studioPanelId(id)}
            aria-label={ariaLabel}
            disabled={disabled}
            tabIndex={id === tabStopId ? 0 : -1}
            onFocus={() => setFocusedId(id)}
            onClick={() => onToggle(id)}
            className={buttonClassName}
          >
            {iconAndDot}
          </button>
        );
        // Disabled toggles always voice their reason; enabled ones tooltip
        // only while icon-collapsed.
        return (
          <ControlTooltip
            key={id}
            content={disabled || labelsCollapsed ? tip : undefined}
            keepWrapper
            blocked={disabled}
          >
            {button}
          </ControlTooltip>
        );
      })}
      <span
        role="status"
        aria-live="polite"
        aria-atomic="true"
        className="sr-only"
      >
        {hasUnseenBrowserActivity
          ? `New ${browserName.toLowerCase()} activity`
          : ""}
      </span>
    </nav>
  );
}
