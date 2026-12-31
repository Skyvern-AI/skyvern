import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { useSearchParams } from "react-router-dom";
import { usePostHog } from "posthog-js/react";
import {
  Cross2Icon,
  EnterFullScreenIcon,
  ExitFullScreenIcon,
} from "@radix-ui/react-icons";

import { PaneErrorBoundary } from "@/components/PaneErrorBoundary";
import { useLogging } from "@/hooks/useLogging";
import { StreamStatusPanel } from "@/routes/streaming/StreamDiagnostics";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useWorkflowTitleStore } from "@/store/WorkflowTitleStore";
import {
  EMBER_ATTENTION_LABEL,
  useEmberHeaderStore,
} from "@/store/useEmberHeaderStore";
import { useManualSignInStore } from "@/store/useManualSignInStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { usePageSlots } from "@/store/PageSlots";
import { useTriggerFocusStore } from "@/store/TriggerFocusStore";
import { cn } from "@/util/utils";

import { workflowBlockTitle } from "../editor/nodes/types";
import { WorkflowBlockIcon } from "../editor/nodes/WorkflowBlockIcon";
import { deriveDropIndicator } from "../editor/sortable/dropIndicator";
import { EmberMarkdown } from "../ember/EmberMarkdown";
import { TemplateInputsCard } from "../ember/cards/TemplateInputsCard";
import { useGlobalWorkflowStatus } from "../hooks/useIsGlobalWorkflow";
import { useRunReadyMadeAgent } from "../hooks/useRunReadyMadeAgent";
import { buildTemplateGuidanceMessage } from "../templateGuidance";
import { WorkflowRunVerificationCodeForm } from "../workflowRun/WorkflowRunVerificationCodeForm";

import { BrowserPaneActions, BrowserPaneViewPills } from "./BrowserPaneHeader";
import { EmberActiveDot, EmberPaneControls } from "./EmberPaneHeader";
import {
  EditorPaneBlockSearch,
  EditorPaneModeToggle,
} from "./EditorPaneHeader";
import { useEditorShowsDoc } from "./useEditorShowsDoc";
import { StudioPaneAttentionDot } from "./StudioPaneAttentionDot";
import { BrowserTab } from "./BrowserTab";
import { EditorTab, type StudioWorkspaceProps } from "./EditorTab";
import { RunTab } from "./RunTab";
import { RunPaneViewToggles } from "./runview/RunPaneHeader";
import { StudioBrowserStream } from "./StudioBrowserStream";
import {
  PANE_HEADER_ICON_BUTTON_CLASS,
  studioPanelId,
  studioTabId,
} from "./constants";
import {
  clampResizeDelta,
  movePaneBy,
  movePaneTo,
  paneExpansionKeyframes,
  paneFlex,
  paneResizable,
  type PaneBounds,
  type PaneWidths,
} from "./paneLayout";
import { paneAccessibleName, paneLabel, paneMeta } from "./paneMeta";
import { usePublishBrowserPaneShowsComputer } from "./useBrowserPaneShowsComputer";
import { useBrowserPaneView } from "./useBrowserPaneView";
import {
  panesCollapsedForDoc,
  panesListEqual,
  panesWithoutDeletedBlocked,
  STUDIO_DOC_MIN_WIDTH,
  STUDIO_PANE_MIN_WIDTH,
  STUDIO_PANE_STRIP_WIDTH_PX,
  STUDIO_STAGE_GAP_PX,
  type StudioPaneId,
} from "./panes";
import { StudioNarrowPaneSwitch } from "./StudioNarrowPaneSwitch";
import { useStudioNarrow } from "./useStudioNarrow";
import { StudioPaneDefaultsProvider } from "./StudioPaneDefaults";
import { useStudioPaneDefaults } from "./StudioPaneDefaultsContext";
import {
  StudioGlobalWorkflowContext,
  StudioPaneCompactContext,
  StudioShellContext,
  StudioWorkflowDeletedContext,
  useStudioGlobalWorkflow,
} from "./StudioShellContext";
import { StudioRunNotice } from "./StudioRunNotice";
import { StudioStageLauncher } from "./StudioStageLauncher";
import { useStudioOnboardingTour } from "./useStudioOnboardingTour";
import { StudioTopBar } from "./StudioTopBar";
import { StudioWorkflowPanels } from "./StudioWorkflowPanels";
import { useStudioPaneIds, useStudioPanes } from "./useStudioPanes";
import { useStudioRunId } from "./useStudioRunId";
import { useRunVisuals } from "./useRunVisuals";

// Below this header width, pane header chrome (view pills, badges) collapses
// to icons — same idea as the run hero, measured per pane, not per viewport.
const PANE_HEADER_COMPACT_BELOW_PX = 480;

// Keyboard step (px) for divider arrow-key resizing.
const DIVIDER_KEY_STEP_PX = 24;

const PANE_DRAG_MIME = "application/x-skyvern-studio-pane";

type PaneReorder = {
  draggingId: StudioPaneId | null;
  // Which edge of this pane the dragged pane would land on; static per drag
  // (arrayMove semantics, same as the editor's block drag).
  placement: "above" | "below" | null;
  onStart: () => void;
  onEnd: () => void;
  onDrop: () => void;
  onMove: (direction: -1 | 1) => void;
};

export function StudioPane({
  id,
  open,
  order,
  flex,
  minWidth,
  expandable = true,
  expandButton = "always",
  reorder,
  onClose,
  expanded,
  expansionTransitioning = false,
  onToggleExpanded,
  transitionFromBounds = null,
  onTransitionEnd,
  title,
  headerExtras,
  headerActions,
  iconBadge,
  emphasizeLabel = false,
  chromeless = false,
  children,
}: {
  id: StudioPaneId;
  open: boolean;
  order: number | undefined;
  flex: string | undefined;
  minWidth?: number;
  expandable?: boolean;
  // "whileExpanded" drops the expand control from the docked header but keeps
  // Restore once the pane is expanded (a folded pane opens expanded).
  expandButton?: "always" | "whileExpanded";
  reorder: PaneReorder;
  onClose: () => void;
  expanded: boolean;
  expansionTransitioning?: boolean;
  onToggleExpanded: () => void;
  transitionFromBounds?: PaneBounds | null;
  onTransitionEnd?: () => void;
  // What the pane shows now, in place of its own icon and name.
  title?: { icon: ReactNode; label: string } | null;
  // Rendered after the pane label (badges, view pills).
  headerExtras?: ReactNode;
  // Rendered right-aligned, before the close button.
  headerActions?: ReactNode;
  // Presence-badge overlay on the pane icon (e.g. the Ember active dot).
  iconBadge?: ReactNode;
  // Bold, never-truncated pane label for headers that lead with a tabset.
  emphasizeLabel?: boolean;
  chromeless?: boolean;
  children: ReactNode;
}) {
  const computer = useStudioBrowserStore((s) => s.showsComputer);
  const { icon: Icon } = paneMeta(id, computer);
  const label = paneLabel(id, computer);
  const accessibleLabel = paneAccessibleName(id, computer);
  const paneRef = useRef<HTMLElement>(null);
  const headerRef = useRef<HTMLDivElement>(null);
  const onTransitionEndRef = useRef(onTransitionEnd);
  onTransitionEndRef.current = onTransitionEnd;
  const hasChrome =
    !chromeless && (headerExtras != null || headerActions != null);
  const [compact, setCompact] = useState(false);
  useLayoutEffect(() => {
    const pane = paneRef.current;
    if (!pane || transitionFromBounds === null) {
      return;
    }

    const finalBounds = pane.getBoundingClientRect();
    const reducedMotion =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (
      reducedMotion ||
      typeof pane.animate !== "function" ||
      finalBounds.width === 0 ||
      finalBounds.height === 0
    ) {
      onTransitionEndRef.current?.();
      return;
    }

    const animation = pane.animate(
      paneExpansionKeyframes(transitionFromBounds, finalBounds),
      {
        duration: 200,
        easing: "cubic-bezier(0.22, 1, 0.36, 1)",
        fill: "both",
      },
    );
    animation.onfinish = () => onTransitionEndRef.current?.();
    return () => {
      animation.onfinish = null;
      animation.cancel();
    };
  }, [transitionFromBounds]);
  // Layout effect + an immediate measure so a narrow pane never paints one
  // frame of full-width labels before the observer's first callback.
  useLayoutEffect(() => {
    const el = headerRef.current;
    if (!hasChrome || !el || typeof ResizeObserver === "undefined") {
      setCompact(false);
      return;
    }
    const apply = (width: number) => {
      // A closed pane measures 0 (display:none); keep its last real state.
      if (width > 0) {
        setCompact(width < PANE_HEADER_COMPACT_BELOW_PX);
      }
    };
    apply(el.getBoundingClientRect().width);
    const observer = new ResizeObserver((entries) => {
      apply(entries[0]?.contentRect.width ?? 0);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [hasChrome]);

  const isDragSource = reorder.draggingId === id;
  const reorderActive = reorder.draggingId !== null;
  // Header buttons (pills, actions, close) must keep working normally: a drag
  // that starts on one is cancelled before it begins.
  const pointerOnControl = useRef(false);
  // Chromium aborts a native drag when the DOM changes inside the dragstart
  // task, and dragstart is a discrete event (sync React flush) — so revealing
  // the drop overlays must wait for the next task.
  const dragEngageTimer = useRef<number | null>(null);
  useEffect(() => {
    return () => {
      if (dragEngageTimer.current !== null) {
        window.clearTimeout(dragEngageTimer.current);
      }
    };
  }, []);
  const [dropHover, setDropHover] = useState(false);
  useEffect(() => {
    if (!reorderActive) {
      setDropHover(false);
    }
  }, [reorderActive]);
  const showDropIndicator =
    dropHover && !isDragSource && reorder.placement !== null;

  return (
    <section
      ref={paneRef}
      id={studioPanelId(id)}
      role="region"
      aria-label={accessibleLabel}
      style={{ order, minWidth: minWidth ?? STUDIO_PANE_MIN_WIDTH[id], flex }}
      className={cn(
        "relative min-h-0 flex-col overflow-hidden bg-slate-elevation1",
        !chromeless &&
          "rounded-lg border border-border dark:border-transparent",
        expanded && "absolute inset-3 z-30",
        transitionFromBounds !== null &&
          "pointer-events-none z-30 will-change-transform",
        open
          ? "flex duration-200 motion-safe:animate-in motion-safe:fade-in"
          : "hidden",
        isDragSource && "opacity-60 motion-safe:transition-opacity",
      )}
    >
      <div
        ref={headerRef}
        role="group"
        tabIndex={0}
        draggable
        aria-label={`${accessibleLabel} pane header`}
        aria-keyshortcuts="Control+Shift+ArrowLeft Control+Shift+ArrowRight"
        onPointerDownCapture={(event) => {
          pointerOnControl.current =
            event.target instanceof Element &&
            event.target.closest("button, a, input, select, textarea") !== null;
        }}
        onDragStart={(event) => {
          if (pointerOnControl.current) {
            event.preventDefault();
            return;
          }
          // Firefox refuses to start a drag without setData; the drop side
          // also checks this type so foreign drags can't trigger a reorder.
          event.dataTransfer.setData(PANE_DRAG_MIME, id);
          event.dataTransfer.effectAllowed = "move";
          dragEngageTimer.current = window.setTimeout(() => {
            dragEngageTimer.current = null;
            reorder.onStart();
          }, 0);
        }}
        onDragEnd={() => {
          // An instantly-cancelled drag can fire dragend before the engage
          // timer; clearing it keeps the overlays from sticking on.
          if (dragEngageTimer.current !== null) {
            window.clearTimeout(dragEngageTimer.current);
            dragEngageTimer.current = null;
          }
          reorder.onEnd();
        }}
        onKeyDown={(event) => {
          if (!(event.metaKey || event.ctrlKey) || !event.shiftKey) {
            return;
          }
          if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
            return;
          }
          event.preventDefault();
          reorder.onMove(event.key === "ArrowLeft" ? -1 : 1);
        }}
        className={cn(
          "flex h-11 shrink-0 cursor-grab select-none items-center gap-2 px-2 [container-name:pane-header] [container-type:inline-size] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring active:cursor-grabbing",
          chromeless && "hidden",
        )}
      >
        {/* The drag hint lives on the grip (icon + label) only, so the header's
            buttons keep their own tooltips instead of inheriting this one. */}
        <span
          className="relative shrink-0"
          title={`Drag to reorder the ${accessibleLabel} pane (or Ctrl/Cmd+Shift+←/→)`}
        >
          {title?.icon ?? (
            <Icon className="size-3.5 text-muted-foreground" aria-hidden />
          )}
          {iconBadge}
        </span>
        <span
          className={cn(
            "text-xs text-foreground",
            emphasizeLabel
              ? "shrink-0 font-semibold"
              : "min-w-0 truncate font-medium",
          )}
          title={`Drag to reorder the ${accessibleLabel} pane (or Ctrl/Cmd+Shift+←/→)`}
        >
          {title?.label ?? label}
        </span>
        <StudioPaneCompactContext.Provider value={compact}>
          {headerExtras}
          <span className="min-w-0 flex-1" />
          {headerActions ? (
            <div
              data-pane-header-actions
              className="flex shrink-0 items-center gap-0.5"
            >
              {headerActions}
            </div>
          ) : null}
        </StudioPaneCompactContext.Provider>
        {expandable && (expandButton === "always" || expanded) ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                type="button"
                onClick={() => {
                  if (!expansionTransitioning) {
                    onToggleExpanded();
                  }
                }}
                aria-disabled={expansionTransitioning}
                aria-label={`${expanded ? "Restore" : "Expand"} ${accessibleLabel} pane`}
                aria-pressed={expanded}
                className={PANE_HEADER_ICON_BUTTON_CLASS}
              >
                {expanded ? (
                  <ExitFullScreenIcon className="size-3.5" />
                ) : (
                  <EnterFullScreenIcon className="size-3.5" />
                )}
              </button>
            </TooltipTrigger>
            <TooltipContent side="bottom">
              {expanded ? "Restore pane" : "Expand to full screen"}
            </TooltipContent>
          </Tooltip>
        ) : null}
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              onClick={onClose}
              aria-label={`Close ${accessibleLabel} pane`}
              className={PANE_HEADER_ICON_BUTTON_CLASS}
            >
              <Cross2Icon className="size-3.5" />
            </button>
          </TooltipTrigger>
          <TooltipContent side="bottom">Close {accessibleLabel}</TooltipContent>
        </Tooltip>
      </div>
      <div className="min-h-0 min-w-0 flex-1">{children}</div>
      {/* Full-pane drop surface while a header drag is live; sits over iframe /
          canvas content that would otherwise swallow dragover events. */}
      {reorderActive ? (
        <div
          data-testid="pane-drop-overlay"
          className={cn(
            "absolute inset-0 z-30 rounded-lg",
            showDropIndicator &&
              "outline-dashed outline-2 -outline-offset-2 outline-blue-500/60",
          )}
          onDragOver={(event) => {
            event.preventDefault();
            event.dataTransfer.dropEffect = "move";
          }}
          onDragEnter={(event) => {
            event.preventDefault();
            setDropHover(true);
          }}
          onDragLeave={() => setDropHover(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDropHover(false);
            if (!event.dataTransfer.types.includes(PANE_DRAG_MIME)) {
              return;
            }
            reorder.onDrop();
          }}
        >
          {showDropIndicator ? (
            <div
              data-testid="pane-drop-indicator"
              data-placement={reorder.placement}
              aria-hidden
              className={cn(
                "pointer-events-none absolute inset-y-2 w-1 rounded-full bg-blue-500 shadow-[0_0_6px_rgba(59,130,246,0.6)] motion-safe:animate-in motion-safe:fade-in",
                reorder.placement === "above" ? "left-1" : "right-1",
              )}
            />
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

/** The Browser pane, named after the selected block while it shows what that block read or made. */
function BrowserStudioPane(
  props: Omit<Parameters<typeof StudioPane>[0], "title">,
) {
  const { view, blockResult, visuals } = useBrowserPaneView();
  const iteration = view !== "live" ? visuals.iteration : null;
  const block =
    view !== "live" && visuals.blockResult?.frame
      ? visuals.blockResult.block
      : (blockResult?.block ?? iteration?.loop);
  return (
    <StudioPane
      {...props}
      title={
        block
          ? {
              icon: (
                <WorkflowBlockIcon
                  workflowBlockType={block.block_type}
                  className="size-3.5 text-muted-foreground"
                />
              ),
              label:
                iteration?.title ??
                block.label ??
                workflowBlockTitle[block.block_type],
            }
          : null
      }
    />
  );
}

/**
 * A pane collapsed so the Doc keeps its width. It stays one click (or
 * Enter/Space) away: the pane opens expanded over the stage.
 */
const studioStripId = (id: StudioPaneId) => `studio-strip-${id}`;

function CollapsedPaneStrip({
  id,
  order,
  leading,
  onOpen,
}: {
  id: StudioPaneId;
  order: number;
  leading: boolean;
  onOpen: () => void;
}) {
  const computer = useStudioBrowserStore((s) => s.showsComputer);
  const { icon: Icon } = paneMeta(id, computer);
  const label = paneAccessibleName(id, computer);
  const browserActivity = useStudioBrowserStore((s) => s.hasUnseenActivity);
  const emberAttention = useEmberHeaderStore((s) => s.attention);
  const activity = id === "browser" && browserActivity;
  const awaiting = id === "ember" ? emberAttention : null;
  const news = activity
    ? ", new activity"
    : awaiting
      ? `, ${EMBER_ATTENTION_LABEL[awaiting]}`
      : "";
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          id={studioStripId(id)}
          type="button"
          onClick={onOpen}
          aria-label={`Show ${label} pane (collapsed to make room for the Doc)${news}`}
          aria-controls={studioPanelId(id)}
          style={{ order, width: STUDIO_PANE_STRIP_WIDTH_PX }}
          className={cn(
            "flex shrink-0 flex-col items-center gap-2 rounded-lg border border-border bg-slate-elevation1 py-3 text-xs font-medium text-muted-foreground dark:border-transparent",
            "hover:bg-accent/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
            leading ? "mr-3" : "ml-3",
          )}
        >
          <span className="relative inline-flex">
            <Icon className="size-3.5 shrink-0" aria-hidden />
            {activity ? (
              <StudioPaneAttentionDot
                tone="activity"
                title={`New ${label.toLowerCase()} activity`}
              />
            ) : awaiting ? (
              <StudioPaneAttentionDot
                tone="waiting"
                title={`Ember, ${EMBER_ATTENTION_LABEL[awaiting]}`}
              />
            ) : null}
          </span>
          <span className="[writing-mode:vertical-rl]">{label}</span>
        </button>
      </TooltipTrigger>
      <TooltipContent side="right">Show {label}</TooltipContent>
    </Tooltip>
  );
}

/**
 * Pointer-drag divider between two open panes. It is exactly the inter-pane
 * gap (STUDIO_STAGE_GAP_PX wide), so the fit math in panes.ts still holds.
 * During the drag it writes flex pins straight to the pane elements (no React
 * re-render per frame); the result commits to the store on release.
 */
function StudioPaneDivider({
  leftId,
  rightId,
  order,
  panes,
  minWidths,
  onCommit,
  onReset,
}: {
  leftId: StudioPaneId;
  rightId: StudioPaneId;
  order: number;
  panes: readonly StudioPaneId[];
  minWidths: Record<StudioPaneId, number>;
  onCommit: (widths: PaneWidths) => void;
  onReset: () => void;
}) {
  const [active, setActive] = useState(false);
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    left: HTMLElement;
    right: HTMLElement;
    leftStart: number;
    rightStart: number;
    leftFlexBefore: string;
    rightFlexBefore: string;
    leftPinned: boolean;
    rightPinned: boolean;
    lastDelta: number;
  } | null>(null);

  const paneElements = () => {
    const left = document.getElementById(studioPanelId(leftId));
    const right = document.getElementById(studioPanelId(rightId));
    return left && right ? { left, right } : null;
  };

  // A pane close/navigation can unmount the divider mid-drag; put back the
  // cursor and transitions it was holding onto.
  useEffect(() => {
    return () => {
      const drag = dragRef.current;
      if (drag) {
        dragRef.current = null;
        drag.left.style.transition = "";
        drag.right.style.transition = "";
        document.body.style.cursor = "";
      }
    };
  }, []);

  const beginDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || dragRef.current) {
      return;
    }
    const els = paneElements();
    if (!els) {
      return;
    }
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      left: els.left,
      right: els.right,
      leftStart: els.left.offsetWidth,
      rightStart: els.right.offsetWidth,
      leftFlexBefore: els.left.style.flex,
      rightFlexBefore: els.right.style.flex,
      leftPinned: paneResizable(leftId, panes),
      rightPinned: paneResizable(rightId, panes),
      lastDelta: 0,
    };
    // Freeze any width transition so the per-frame pins land instantly.
    els.left.style.transition = "none";
    els.right.style.transition = "none";
    document.body.style.cursor = "col-resize";
    setActive(true);
  };

  const moveDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || event.pointerId !== drag.pointerId) {
      return;
    }
    const delta = Math.round(
      clampResizeDelta(
        event.clientX - drag.startX,
        { id: leftId, width: drag.leftStart, min: minWidths[leftId] },
        { id: rightId, width: drag.rightStart, min: minWidths[rightId] },
      ),
    );
    drag.lastDelta = delta;
    // Only non-greedy neighbors get pinned; a greedy neighbor keeps flexing so
    // the row always fills (the neighbors' total is preserved either way).
    if (drag.leftPinned) {
      drag.left.style.flex = `0 1 ${drag.leftStart + delta}px`;
    }
    if (drag.rightPinned) {
      drag.right.style.flex = `0 1 ${drag.rightStart - delta}px`;
    }
  };

  const endDrag = () => {
    const drag = dragRef.current;
    if (!drag) {
      return;
    }
    dragRef.current = null;
    drag.left.style.transition = "";
    drag.right.style.transition = "";
    document.body.style.cursor = "";
    setActive(false);
    if (drag.lastDelta === 0) {
      // Nothing moved: put back whatever React had written so the DOM and the
      // (unchanged) store stay in agreement.
      drag.left.style.flex = drag.leftFlexBefore;
      drag.right.style.flex = drag.rightFlexBefore;
      return;
    }
    const widths: PaneWidths = {};
    if (drag.leftPinned) {
      widths[leftId] = drag.leftStart + drag.lastDelta;
    }
    if (drag.rightPinned) {
      widths[rightId] = drag.rightStart - drag.lastDelta;
    }
    if (Object.keys(widths).length === 0) {
      return;
    }
    onCommit(widths);
  };

  const keyResize = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
      return;
    }
    event.preventDefault();
    const els = paneElements();
    if (!els) {
      return;
    }
    const delta = Math.round(
      clampResizeDelta(
        event.key === "ArrowLeft" ? -DIVIDER_KEY_STEP_PX : DIVIDER_KEY_STEP_PX,
        { id: leftId, width: els.left.offsetWidth, min: minWidths[leftId] },
        { id: rightId, width: els.right.offsetWidth, min: minWidths[rightId] },
      ),
    );
    if (delta === 0) {
      return;
    }
    const widths: PaneWidths = {};
    if (paneResizable(leftId, panes)) {
      widths[leftId] = els.left.offsetWidth + delta;
    }
    if (paneResizable(rightId, panes)) {
      widths[rightId] = els.right.offsetWidth - delta;
    }
    if (Object.keys(widths).length === 0) {
      return;
    }
    onCommit(widths);
  };

  const computer = useStudioBrowserStore((s) => s.showsComputer);
  const leftLabel = paneAccessibleName(leftId, computer);
  const rightLabel = paneAccessibleName(rightId, computer);
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={`Resize ${leftLabel} and ${rightLabel}`}
      tabIndex={0}
      title="Drag to resize · double-click to reset all widths · arrow keys to adjust"
      style={{ order, width: STUDIO_STAGE_GAP_PX }}
      onPointerDown={beginDrag}
      onPointerMove={moveDrag}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onLostPointerCapture={endDrag}
      onDoubleClick={onReset}
      onKeyDown={keyResize}
      className="group relative shrink-0 cursor-col-resize touch-none focus-visible:outline-none"
    >
      <span
        aria-hidden
        className={cn(
          "absolute inset-y-3 left-1/2 w-0.5 -translate-x-1/2 rounded-full motion-safe:transition-colors",
          active
            ? "bg-muted-foreground"
            : "bg-transparent group-hover:bg-border group-focus-visible:bg-ring",
        )}
      />
    </div>
  );
}

/**
 * Panes shell: the top bar's pane toggles (Ember, Editor, Browser, Overview)
 * each toggle a pane; open panes share the stage side by side in click order
 * (?panes=). The Ember chat is portaled into its pane from Workspace.
 */
export function StudioShell(props: StudioWorkspaceProps) {
  const [searchParams] = useSearchParams();
  const postHog = usePostHog();
  const openedWorkflowIds = useRef(new Set<string>());
  const workflowPermanentId = props.workflow.workflow_permanent_id;
  const globalWorkflow = useGlobalWorkflowStatus();

  useEffect(() => {
    if (openedWorkflowIds.current.has(workflowPermanentId)) return;
    openedWorkflowIds.current.add(workflowPermanentId);
    postHog.capture("studio.opened", {
      org_id: props.workflow.organization_id,
      workflow_permanent_id: workflowPermanentId,
      via: searchParams.get("via"),
    });
  }, [
    postHog,
    props.workflow.organization_id,
    searchParams,
    workflowPermanentId,
  ]);

  return (
    <StudioWorkflowDeletedContext.Provider
      value={props.workflow.deleted_at ?? null}
    >
      <StudioGlobalWorkflowContext.Provider value={globalWorkflow}>
        <StudioPaneDefaultsProvider
          hasBlocks={props.workflow.workflow_definition.blocks.length > 0}
        >
          <StudioStage {...props} />
        </StudioPaneDefaultsProvider>
      </StudioGlobalWorkflowContext.Provider>
    </StudioWorkflowDeletedContext.Provider>
  );
}

function PaneNotice({ children }: { children: ReactNode }) {
  return (
    <div className="flex h-full items-center justify-center p-4">
      <p className="max-w-xs text-center text-sm text-muted-foreground">
        {children}
      </p>
    </div>
  );
}

/** Ember's pane on one of our originals: the same words and the same card as on a copy. Its run makes the copy. */
function ReadyMadeAgentIntro({
  workflow,
}: {
  workflow: StudioWorkspaceProps["workflow"];
}) {
  const { copyAndRun } = useRunReadyMadeAgent();
  return (
    // Reversed, so a pane too low for all of it opens at the end like the chat, with the button in view.
    <div className="flex h-full flex-col-reverse overflow-y-auto p-4">
      <div className="mb-auto space-y-3">
        <div className="pl-1 text-[13px] leading-[1.55] text-foreground dark:text-slate-200">
          <EmberMarkdown
            text={buildTemplateGuidanceMessage(workflow, { original: true })}
          />
        </div>
        <TemplateInputsCard
          original
          onRun={(values, pressedOn) => copyAndRun(workflow, values, pressedOn)}
        />
      </div>
    </div>
  );
}

/**
 * Pane body while the source agent is deleted: the pane's normal content would
 * operate on the missing workflow (Ember chats, editor saves, debug
 * browsers), so it never mounts — runs stay viewable from the run panes.
 */
function WorkflowDeletedPaneNotice() {
  return <PaneNotice>Source agent deleted — this run is view-only.</PaneNotice>;
}

export function EmbeddedBrowserOverlays({
  runId,
  showArchivedRecording,
}: {
  runId: string | undefined;
  showArchivedRecording: boolean;
}) {
  const visuals = useRunVisuals(runId);
  const archived =
    showArchivedRecording &&
    visuals.recordingArchived &&
    visuals.recordingUrls.length === 0;

  return (
    <>
      {archived ? (
        <div className="absolute inset-0 z-[1] flex items-center justify-center bg-slate-950">
          <StreamStatusPanel
            diagnostic={{
              title: "Recording archived",
              detail: "To request restoration, contact support@skyvern.com.",
            }}
          />
        </div>
      ) : null}
      <div className="absolute inset-x-0 top-0 z-10">
        <WorkflowRunVerificationCodeForm workflowRunId={runId} />
      </div>
    </>
  );
}

function StudioStage(props: StudioWorkspaceProps) {
  const [searchParams] = useSearchParams();
  const postHog = usePostHog();
  const logging = useLogging();
  const embedded = searchParams.get("embed") === "true";
  const globalWorkflow = useStudioGlobalWorkflow();
  // The tour shows once per person, so it waits for an agent they can edit.
  useStudioOnboardingTour(
    !embedded && globalWorkflow === false,
    props.workflow.workflow_permanent_id,
  );
  const { panes, closePane, openPane, setPanesOrder } = useStudioPanes();
  // Embedded run views keep their own layout at any iframe width.
  const narrow = useStudioNarrow() && !embedded;
  const paneIds = useStudioPaneIds();
  const { workflowTriggersPanel: WorkflowTriggersPanel } = usePageSlots();
  const triggerFocus = useTriggerFocusStore();
  const editorShowsDoc = useEditorShowsDoc();
  const {
    registerStageElement,
    paneWidths,
    setPaneWidths,
    resetPaneWidths,
    entryId,
  } = useStudioPaneDefaults();
  const runId = useStudioRunId();
  usePublishBrowserPaneShowsComputer(props.workflow, runId);
  const workflowDeleted = Boolean(props.workflow.deleted_at);
  const reportPaneCrash = (
    pane: string,
    error: unknown,
    componentStack?: string | null,
  ) => {
    logging.error("Studio pane crashed", {
      error_source: "studio_pane",
      pane,
      component_stack: componentStack,
      workflow_permanent_id: props.workflow.workflow_permanent_id,
      error,
    });
    if (typeof postHog?.captureException === "function") {
      postHog.captureException(error, { error_source: "studio_pane", pane });
    }
  };
  // The title store is normally seeded by the embedded Workspace's canvas,
  // which never mounts for a deleted agent — seed it here instead.
  const initializeTitle = useWorkflowTitleStore((s) => s.initializeTitle);
  const initialTitle = props.initialTitle;
  useEffect(() => {
    if (workflowDeleted) {
      initializeTitle(initialTitle);
    }
  }, [workflowDeleted, initialTitle, initializeTitle]);
  const [draggingPaneId, setDraggingPaneId] = useState<StudioPaneId | null>(
    null,
  );
  const [expandedPaneId, setExpandedPaneId] = useState<StudioPaneId | null>(
    null,
  );
  const [paneTransition, setPaneTransition] = useState<{
    id: StudioPaneId;
    fromBounds: PaneBounds;
  } | null>(null);
  const previousPanesRef = useRef(panes);
  const [emberPortalEl, setEmberPortalEl] = useState<HTMLElement | null>(null);

  // The live browser stream is mounted once into this detached host and
  // re-parented into the owning pane, so it never remounts on pane changes.
  const [streamHostEl] = useState(() => {
    const el = document.createElement("div");
    el.className = "h-full w-full";
    return el;
  });
  const [editorStreamSlot, setEditorStreamSlot] = useState<HTMLElement | null>(
    null,
  );
  const [browserStreamSlot, setBrowserStreamSlot] =
    useState<HTMLElement | null>(null);
  const [runStreamSlot, setRunStreamSlot] = useState<HTMLElement | null>(null);
  const [streamHolderEl, setStreamHolderEl] = useState<HTMLElement | null>(
    null,
  );

  const activeExpandedPaneId =
    expandedPaneId !== null && panes.includes(expandedPaneId)
      ? expandedPaneId
      : null;
  // Keep the surrounding layout mounted while the active pane grows over it.
  // Once the pane covers the stage, hiding the panes underneath is invisible.
  const [stageEl, setStageEl] = useState<HTMLElement | null>(null);
  const stageRef = useCallback(
    (el: HTMLElement | null) => {
      registerStageElement(el);
      setStageEl(el);
    },
    [registerStageElement],
  );
  const [stageWidth, setStageWidth] = useState(0);
  useLayoutEffect(() => {
    if (!stageEl) return;
    setStageWidth(stageEl.clientWidth);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() =>
      setStageWidth(stageEl.clientWidth),
    );
    observer.observe(stageEl);
    return () => observer.disconnect();
  }, [stageEl]);
  // Collapsed panes stay in the open list (and come back as the stage widens);
  // only the row layout skips them.
  const docMode = editorShowsDoc && !narrow && !embedded;
  const collapsedPanes = docMode ? panesCollapsedForDoc(panes, stageWidth) : [];
  const rowPanes = panes.filter((id) => !collapsedPanes.includes(id));
  const collapsedPanesRef = useRef(collapsedPanes);
  collapsedPanesRef.current = collapsedPanes;
  const minWidths: Record<StudioPaneId, number> = {
    ...STUDIO_PANE_MIN_WIDTH,
    ...(docMode ? { editor: STUDIO_DOC_MIN_WIDTH } : {}),
  };

  // Phone width: one pane at a time. A newly opened pane (a run start, the
  // switch below) becomes the shown one.
  const [narrowPick, setNarrowPick] = useState<StudioPaneId | null>(null);
  const [seenPanes, setSeenPanes] = useState(panes);
  if (!panesListEqual(seenPanes, panes)) {
    const added = panes.find((id) => !seenPanes.includes(id));
    setSeenPanes(panes);
    if (added) setNarrowPick(added);
  }
  // Closed panes stay mounted (CSS-hidden); Triggers waits for its first open
  // so a visit that never opens it never loads the trigger list.
  const [triggersOpened, setTriggersOpened] = useState(false);
  if (!triggersOpened && panes.includes("triggers")) setTriggersOpened(true);
  const narrowShown =
    narrowPick !== null && panes.includes(narrowPick) ? narrowPick : panes[0];
  const narrowSwitchIds = (
    workflowDeleted ? panesWithoutDeletedBlocked(paneIds) : [...paneIds]
  ).filter((id) => id !== "overview" || runId || panes.includes(id));
  const showNarrowPane = (id: StudioPaneId) => {
    setNarrowPick(id);
    if (!panes.includes(id)) openPane(id);
  };

  const visiblePanes = narrow
    ? narrowShown
      ? [narrowShown]
      : []
    : activeExpandedPaneId && paneTransition === null
      ? [activeExpandedPaneId]
      : rowPanes;
  const browserOpen = visiblePanes.includes("browser");
  const editorOpen = visiblePanes.includes("editor");
  const overviewOpen = visiblePanes.includes("overview");

  const toggleExpandedPane = (id: StudioPaneId) => {
    const pane = document.getElementById(studioPanelId(id));
    if (pane) {
      const { left, top, width, height } = pane.getBoundingClientRect();
      if (width > 0 && height > 0) {
        setPaneTransition({
          id,
          fromBounds: { left, top, width, height },
        });
      }
    }
    // A folded pane's strip unmounts as it opens over the stage, and its
    // restore button hides as it folds again; keep keyboard focus with it.
    if (collapsedPanes.includes(id)) {
      focusAfterRef.current =
        activeExpandedPaneId === id ? studioStripId(id) : studioPanelId(id);
    }
    setExpandedPaneId((current) => (current === id ? null : id));
  };
  const focusAfterRef = useRef<string | null>(null);
  useEffect(() => {
    const target = focusAfterRef.current;
    if (target === null) return;
    const el = document.getElementById(target);
    if (!el) return;
    focusAfterRef.current = null;
    (
      el.querySelector<HTMLElement>('[role="group"][tabindex="0"]') ?? el
    ).focus();
  });

  const restoreExpandedPane = useCallback(() => {
    setExpandedPaneId(null);
    setPaneTransition(null);
  }, []);
  const isPaneFolded = useCallback(
    (id: StudioPaneId) => collapsedPanesRef.current.includes(id),
    [],
  );
  // Keyed on the lists' contents, so consumers re-render when what is on screen changes.
  const visibleKey = visiblePanes.join(",");
  // The row stays mounted under a pane that is still growing over the stage.
  const isPaneOnScreen = useCallback(
    (id: StudioPaneId) =>
      visibleKey.split(",").includes(id) &&
      (activeExpandedPaneId === null || activeExpandedPaneId === id),
    [visibleKey, activeExpandedPaneId],
  );
  // Resolved after the render that applies the open, so a pane that was
  // closed and folds as it opens (the Doc leaves no room) is shown too.
  const [pendingShow, setPendingShow] = useState<{ id: StudioPaneId } | null>(
    null,
  );
  const showPane = useCallback((id: StudioPaneId) => {
    setNarrowPick(id);
    setPendingShow({ id });
  }, []);
  useLayoutEffect(() => {
    if (pendingShow === null) return;
    setPendingShow(null);
    if (collapsedPanesRef.current.includes(pendingShow.id)) {
      setPaneTransition(null);
      setExpandedPaneId(pendingShow.id);
    }
  }, [pendingShow]);
  // Someone asked to sign in themselves: the page they sign in on must show.
  useLayoutEffect(
    () =>
      useManualSignInStore.subscribe((state, previous) => {
        if (
          state.browserSessionId !== null &&
          state.browserSessionId !== previous.browserSessionId
        ) {
          showPane("browser");
        }
      }),
    [showPane],
  );

  useEffect(() => {
    restoreExpandedPane();
  }, [entryId, restoreExpandedPane]);

  useEffect(() => {
    const previousPanes = previousPanesRef.current;
    previousPanesRef.current = panes;
    if (expandedPaneId !== null && !panesListEqual(previousPanes, panes)) {
      setExpandedPaneId(null);
      setPaneTransition(null);
    }
  }, [expandedPaneId, panes]);

  // Move the persistent stream node into the highest-priority open surface:
  // Browser pane > Overview pane with a live block run (runStreamSlot registers
  // only then) > Editor PiP > offscreen park, which keeps the socket warm.
  useLayoutEffect(() => {
    const activeSlot = browserOpen
      ? browserStreamSlot
      : overviewOpen && runStreamSlot
        ? runStreamSlot
        : editorOpen
          ? editorStreamSlot
          : null;
    const dest = activeSlot ?? streamHolderEl;
    if (dest && streamHostEl.parentElement !== dest) {
      // BrowserStream re-asserts scaleViewport on its own resize, so it rescales
      // itself on re-parent to a different-sized slot — no resize nudge needed.
      dest.appendChild(streamHostEl);
    }
  }, [
    browserOpen,
    editorOpen,
    overviewOpen,
    editorStreamSlot,
    browserStreamSlot,
    runStreamSlot,
    streamHolderEl,
    streamHostEl,
  ]);

  const shellContextValue = useMemo(
    () => ({
      organizationId: props.workflow.organization_id,
      emberPortalEl,
      setEditorStreamSlot,
      setBrowserStreamSlot,
      setRunStreamSlot,
      restoreExpandedPane,
      showPane,
      isPaneFolded,
      isPaneOnScreen,
    }),
    [
      emberPortalEl,
      props.workflow.organization_id,
      restoreExpandedPane,
      showPane,
      isPaneFolded,
      isPaneOnScreen,
    ],
  );

  // The ✕ unmounts with its pane, so hand focus back to the pane's toggle.
  const closeWithFocus = (id: StudioPaneId) => {
    setExpandedPaneId((current) => (current === id ? null : current));
    setPaneTransition((current) => (current?.id === id ? null : current));
    closePane(id);
    if (narrow) {
      // The pane's top-bar toggle is hidden at phone width; focus moves to the
      // pane switch once it shows the next pane.
      focusPaneSwitchRef.current = true;
    } else {
      document.getElementById(studioTabId(id))?.focus();
    }
  };
  const focusPaneSwitchRef = useRef(false);
  useEffect(() => {
    if (!focusPaneSwitchRef.current) return;
    focusPaneSwitchRef.current = false;
    const paneSwitch = document.querySelector("[data-studio-pane-switch]");
    (
      paneSwitch?.querySelector<HTMLElement>("button[aria-pressed=true]") ??
      paneSwitch?.querySelector<HTMLElement>("button")
    )?.focus();
  });

  // Reorder is otherwise invisible to assistive tech (only CSS order moves),
  // so voice the result through the polite live region below.
  const [reorderAnnouncement, setReorderAnnouncement] = useState("");
  const commitOrder = (movedId: StudioPaneId, next: StudioPaneId[]) => {
    if (panesListEqual(next, panes)) {
      return;
    }
    setPanesOrder(next);
    setReorderAnnouncement(
      `${paneAccessibleName(movedId, useStudioBrowserStore.getState().showsComputer)} pane moved to position ${
        next.indexOf(movedId) + 1
      } of ${next.length}`,
    );
  };

  const paneProps = (id: StudioPaneId) => {
    const index = panes.indexOf(id);
    return {
      id,
      chromeless: embedded,
      open: index >= 0 && visiblePanes.includes(id),
      // Panes take even slots and the dividers between them take odd slots.
      order: index >= 0 ? index * 2 : undefined,
      flex:
        index < 0
          ? undefined
          : narrow
            ? "1 1 0%"
            : paneFlex(id, rowPanes, paneWidths),
      minWidth: narrow ? 0 : minWidths[id],
      expandable: !narrow,
      onClose: () => closeWithFocus(id),
      expanded: !narrow && activeExpandedPaneId === id,
      expansionTransitioning: paneTransition !== null,
      onToggleExpanded: () => toggleExpandedPane(id),
      transitionFromBounds:
        paneTransition?.id === id ? paneTransition.fromBounds : null,
      onTransitionEnd: () =>
        setPaneTransition((current) => (current?.id === id ? null : current)),
      reorder: {
        draggingId: draggingPaneId,
        placement:
          draggingPaneId === null
            ? null
            : (deriveDropIndicator({
                order: [...panes],
                activeId: draggingPaneId,
                overId: id,
              })?.placement ?? null),
        onStart: () => setDraggingPaneId(id),
        onEnd: () => setDraggingPaneId(null),
        onDrop: () => {
          if (draggingPaneId !== null && draggingPaneId !== id) {
            commitOrder(draggingPaneId, movePaneTo(panes, draggingPaneId, id));
          }
          setDraggingPaneId(null);
        },
        onMove: (direction: -1 | 1) =>
          commitOrder(id, movePaneBy(panes, id, direction)),
      },
    };
  };

  return (
    <StudioShellContext.Provider value={shellContextValue}>
      {/* Studio-scoped tooltip timing: the app has no global provider, so this
          only affects Radix tooltips inside the shell. */}
      <TooltipProvider delayDuration={200} skipDelayDuration={300}>
        <div className="flex h-full w-full flex-col">
          {embedded ? null : (
            <div className="shrink-0 overflow-x-auto">
              <StudioTopBar />
            </div>
          )}
          {embedded ? null : <StudioRunNotice />}
          {embedded || overviewOpen ? null : (
            <WorkflowRunVerificationCodeForm workflowRunId={runId} />
          )}
          <div className="flex min-h-0 min-w-0 flex-1">
            {/* Panes keep a fixed DOM order (stable mounts for the canvas, chat and
              stream slots); the CSS order carries the layout order instead, so
              screen-reader/Tab order stays the fixed order, not the visual one.
              Reordering (drag or keyboard) only rewrites CSS order — panes and
              the stream singleton never remount. */}
            <div
              ref={stageRef}
              className={cn(
                "relative flex min-h-0 min-w-0 flex-1 overflow-hidden",
                embedded ? "p-0" : narrow ? "p-2" : "p-3",
              )}
            >
              <StudioPane
                {...paneProps("ember")}
                headerActions={<EmberPaneControls />}
                iconBadge={globalWorkflow ? undefined : <EmberActiveDot />}
              >
                {workflowDeleted ? (
                  <WorkflowDeletedPaneNotice />
                ) : globalWorkflow ? (
                  <ReadyMadeAgentIntro workflow={props.workflow} />
                ) : (
                  <div className="relative h-full w-full">
                    {/* The chat stays mounted throughout recording. Its transcript
                        owns the live recording chapter and its independent scroll. */}
                    <div ref={setEmberPortalEl} className="h-full w-full" />
                  </div>
                )}
              </StudioPane>
              <StudioPane
                {...paneProps("editor")}
                headerExtras={<EditorPaneModeToggle />}
                headerActions={<EditorPaneBlockSearch />}
              >
                {/* Embedded run views never mount the authoring canvas: aside
                    from doing unnecessary work, its data-tour targets can
                    launch the editor onboarding overlay over the iframe. */}
                {embedded ? null : workflowDeleted ? (
                  <WorkflowDeletedPaneNotice />
                ) : (
                  <EditorTab {...props} />
                )}
              </StudioPane>
              {/* Kept mounted (CSS-hidden) so its stream slot stays registered;
                the persistent stream node is re-parented in, not remounted. */}
              <BrowserStudioPane
                {...paneProps("browser")}
                headerExtras={<BrowserPaneViewPills />}
                headerActions={<BrowserPaneActions />}
              >
                <PaneErrorBoundary
                  key={`${props.workflow.workflow_permanent_id}:browser`}
                  pane="browser"
                  onError={(error, componentStack) =>
                    reportPaneCrash("browser", error, componentStack)
                  }
                >
                  <BrowserTab />
                  {embedded ? (
                    <EmbeddedBrowserOverlays
                      runId={runId}
                      showArchivedRecording={
                        searchParams.get("view") === "recording"
                      }
                    />
                  ) : null}
                </PaneErrorBoundary>
              </BrowserStudioPane>
              <StudioPane
                {...paneProps("overview")}
                expandButton="whileExpanded"
                emphasizeLabel
                headerExtras={<RunPaneViewToggles />}
              >
                <PaneErrorBoundary
                  key={`${props.workflow.workflow_permanent_id}:run`}
                  pane="run"
                  onError={(error, componentStack) =>
                    reportPaneCrash("run", error, componentStack)
                  }
                >
                  <RunTab />
                </PaneErrorBoundary>
              </StudioPane>
              {WorkflowTriggersPanel &&
              triggersOpened &&
              paneIds.includes("triggers") ? (
                <StudioPane {...paneProps("triggers")}>
                  <PaneErrorBoundary
                    key={`${props.workflow.workflow_permanent_id}:triggers`}
                    pane="triggers"
                    onError={(error, componentStack) =>
                      reportPaneCrash("triggers", error, componentStack)
                    }
                  >
                    <WorkflowTriggersPanel
                      workflowPermanentId={props.workflow.workflow_permanent_id}
                      focusTriggerId={triggerFocus.triggerId ?? undefined}
                      focusRequest={triggerFocus.request}
                    />
                  </PaneErrorBoundary>
                </StudioPane>
              ) : null}
              {/* Dividers are the inter-pane gaps; stateless, so unlike the panes
                they can re-render freely as the open list changes. */}
              {!narrow &&
              (activeExpandedPaneId === null || paneTransition !== null)
                ? rowPanes.slice(1).map((rightId, index) => (
                    <StudioPaneDivider
                      key={`${rowPanes[index]}:${rightId}`}
                      leftId={rowPanes[index]!}
                      rightId={rightId}
                      // Just before the right pane, so a strip between the
                      // two sits left of the divider.
                      order={panes.indexOf(rightId) * 2 - 1}
                      panes={rowPanes}
                      minWidths={minWidths}
                      onCommit={setPaneWidths}
                      onReset={resetPaneWidths}
                    />
                  ))
                : null}
              {activeExpandedPaneId === null
                ? collapsedPanes.map((id) => (
                    <CollapsedPaneStrip
                      key={id}
                      id={id}
                      order={panes.indexOf(id) * 2}
                      leading={panes.indexOf(id) === 0}
                      onOpen={() => toggleExpandedPane(id)}
                    />
                  ))
                : null}
              {!embedded && panes.length === 0 ? <StudioStageLauncher /> : null}
              {embedded ? null : <StudioWorkflowPanels />}
              <span
                role="status"
                aria-live="polite"
                aria-atomic="true"
                className="sr-only"
              >
                {reorderAnnouncement}
              </span>
            </div>
          </div>
          {narrow && !embedded ? (
            <StudioNarrowPaneSwitch
              ids={narrowSwitchIds}
              shown={narrowShown}
              onShow={showNarrowPane}
            />
          ) : null}
          <div
            ref={setStreamHolderEl}
            aria-hidden
            className="h-0 w-0 overflow-hidden"
          />
          {createPortal(
            <PaneErrorBoundary
              key={`${props.workflow.workflow_permanent_id}:browser_stream`}
              pane="browser_stream"
              onError={(error, componentStack) =>
                reportPaneCrash("browser_stream", error, componentStack)
              }
            >
              <StudioBrowserStream visiblePanes={visiblePanes} />
            </PaneErrorBoundary>,
            streamHostEl,
          )}
        </div>
      </TooltipProvider>
    </StudioShellContext.Provider>
  );
}
