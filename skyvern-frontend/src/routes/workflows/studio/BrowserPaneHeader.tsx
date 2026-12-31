import {
  CodeIcon,
  DotsHorizontalIcon,
  GlobeIcon,
  ImageIcon,
  OpenInNewWindowIcon,
  PlayIcon,
  ReloadIcon,
  TableIcon,
} from "@radix-ui/react-icons";
import { AxiosError } from "axios";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { usePageSlots } from "@/store/PageSlots";
import { adoptDebugSession } from "@/routes/workflows/hooks/useDebugSessionQuery";
import { runIsRetryWaiting } from "@/routes/workflows/workflowRun/runRetryState";
import type { StreamState } from "@/routes/streaming/streamState";
import { EXTERNAL_BROWSER_DIAGNOSTIC } from "@/routes/streaming/StreamDiagnostics";

import { getClient } from "@/api/AxiosClient";
import { DebugSessionApiResponse } from "@/api/types";
import { PowerIcon } from "@/components/icons/PowerIcon";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useExternalBrowserSession } from "@/hooks/useExternalBrowserSession";
import { useSettingsStore } from "@/store/SettingsStore";
import { useStudioBrowserStore } from "@/store/useStudioBrowserStore";
import { cn } from "@/util/utils";

import {
  PANE_HEADER_ICON_BUTTON_CLASS,
  PANE_TAB_TRIGGER_CLASS,
} from "./constants";
import { PaneHeaderDivider } from "./PaneHeaderDivider";
import { browserIsLive } from "./browserLiveStatus";
import { scrollFadeClass, useScrollEdges } from "./useScrollEdges";
import { runStarting, runStartupPlaceholder } from "./browserPaneView";
import { useBrowserStartFailure } from "./browserStartFailure";
import { ControlTooltip } from "./ControlTooltip";
import { useBrowserPaneView } from "./useBrowserPaneView";
import { useExecutingBlockRun } from "./useExecutingBlockRun";
import { useSwitchDebugBrowser } from "./useSwitchDebugBrowser";
import { useStudioPaneCompact } from "./StudioShellContext";

const MENU_ITEM_CLASS =
  "cursor-pointer gap-2 rounded px-2 py-1.5 pr-3 text-xs font-medium focus:text-foreground";

const FINISHED_RUN_BROWSER_LABEL =
  "This run has finished and its browser was closed — this is the Studio browser, not the run's";
const FINISHED_RUN_STUDIO_BROWSER_LABEL =
  "This run has finished — this is the Studio browser, not the one it ran in";
const FINISHED_RUN_OWN_BROWSER_LABEL =
  "This run has finished — this is the browser it ran in";

// Status, not a switch: with no run open there is nothing to toggle to, but
// the user still needs to know whether the browser they see is up yet.
function BrowserLiveStatus({
  state,
  stoppedHint,
  stoppedLabel = "Browser stopped",
  startingLabel = "Starting browser…",
  startingPending = true,
}: {
  state: "starting" | "live" | "stopped";
  stoppedHint?: string;
  stoppedLabel?: string;
  startingLabel?: string;
  startingPending?: boolean;
}) {
  // A browser that is up says so with its picture; only starting and stopped need words.
  if (state === "live") return null;
  return (
    <span
      role="status"
      data-testid="browser-pane-live-status"
      title={state === "stopped" ? stoppedHint : undefined}
      className="inline-flex h-7 shrink-0 items-center gap-1.5 px-1.5 text-xs font-medium text-muted-foreground"
    >
      {state === "starting" && startingPending ? (
        <ReloadIcon aria-hidden className="h-3 w-3 motion-safe:animate-spin" />
      ) : (
        <span
          aria-hidden
          className={cn(
            "h-1.5 w-1.5 rounded-full",
            state === "starting" ? "bg-success" : "bg-muted-foreground/50",
          )}
        />
      )}
      {state === "starting" ? startingLabel : stoppedLabel}
    </span>
  );
}

function statusFromStream(
  stream: StreamState | undefined,
): "starting" | "live" | "stopped" {
  return stream === "live" || stream === "stopped" ? stream : "starting";
}

export function BrowserPaneViewPills() {
  const compact = useStudioPaneCompact();
  const { ref: tabsListRef, edges } = useScrollEdges();
  const {
    view,
    setView,
    visuals,
    inspectingRun,
    liveSurface,
    runInDebugSession,
    emberBrowserFocused,
    runBrowserClosed,
    debugBrowserSessionId,
    runningBrowserSessionId,
    debugMachineId,
    runId,
    recordingAvailable,
    screenshotsAvailable,
    liveAvailable,
  } = useBrowserPaneView();
  const startFailure = useBrowserStartFailure();
  const loadingBrowser = useSettingsStore((s) => s.isLoadingABrowser);
  // Studio's stream never reports ready to the route, so isLoadingABrowser
  // alone stays true after the browser is up.
  const debugStream = useStudioBrowserStore((s) => s.debugStream);
  const debugReconnecting = useStudioBrowserStore((s) => s.debugReconnecting);
  const runStream = useStudioBrowserStore((s) => s.runStream);
  const runningBrowserStream = useStudioBrowserStore(
    (s) => s.emberRunningBrowserStream,
  );
  const showsComputer = useStudioBrowserStore((s) => s.showsComputer);
  const { isExternal: runBrowserExternal } = useExternalBrowserSession(
    liveSurface === "run" ? visuals.workflowRun?.browser_session_id : null,
  );
  const browserLive = browserIsLive({
    liveSurface,
    debugBrowserSessionId,
    debugStream,
    runId,
    runStream,
    runningBrowserSessionId,
    runningBrowserStream,
  });

  if (liveSurface === "starting") {
    return (
      <BrowserLiveStatus
        state="starting"
        startingLabel={runStarting(showsComputer).title}
      />
    );
  }

  // Recording and Screenshots only ever replay a workflow run; with none open
  // they would point at an old run or at nothing, and Live alone is no switch.
  if (!inspectingRun) {
    // The latest run is running in its own browser, so Live shows that run
    // rather than the debug browser: name it.
    if (liveSurface === "run") {
      // Same conditions under which the pane body holds the stream back.
      const startingUp =
        visuals.provisioning ||
        (visuals.workflowRun != null && runIsRetryWaiting(visuals.workflowRun));
      const startup =
        visuals.provisioning &&
        visuals.workflowRun &&
        !runIsRetryWaiting(visuals.workflowRun)
          ? runStartupPlaceholder(visuals.workflowRun, showsComputer)
          : null;
      // Run status alone says Live while the stream is still connecting or
      // after it dropped; only the stream knows whether frames are painting.
      const runState = startingUp
        ? "starting"
        : browserLive
          ? "live"
          : statusFromStream(
              runStream && runStream.workflowRunId === runId
                ? runStream.state
                : undefined,
            );
      return (
        <>
          <span
            data-testid="browser-pane-run-cue"
            className="min-w-0 truncate px-1.5 text-xs font-medium text-muted-foreground"
          >
            {showsComputer ? "Run" : "Run browser"}
          </span>
          <BrowserLiveStatus
            state={runState}
            startingLabel={
              startup?.title ?? (showsComputer ? "Connecting…" : undefined)
            }
            startingPending={startup?.pending}
            stoppedHint={
              runBrowserExternal
                ? EXTERNAL_BROWSER_DIAGNOSTIC.title
                : showsComputer
                  ? "The run's live view ended"
                  : "The run's browser stream ended"
            }
            // External runs never stream, so "stopped" here is not a dead browser.
            stoppedLabel={
              runBrowserExternal
                ? "No live view"
                : showsComputer
                  ? "Live view ended"
                  : undefined
            }
          />
        </>
      );
    }
    if (liveSurface === "selected") {
      return (
        <>
          <span
            data-testid="browser-pane-running-browser-cue"
            title={`Ember is using ${runningBrowserSessionId}`}
            className="min-w-0 truncate px-1.5 text-xs font-medium text-muted-foreground"
          >
            Your browser
          </span>
          <BrowserLiveStatus
            state={
              browserLive
                ? "live"
                : statusFromStream(
                    runningBrowserStream?.browserSessionId ===
                      runningBrowserSessionId
                      ? runningBrowserStream?.state
                      : undefined,
                  )
            }
            stoppedHint="The browser's stream ended"
          />
        </>
      );
    }
    if (startFailure) {
      return null;
    }
    // A machine's browser has no stream to report on.
    if (debugBrowserSessionId && debugMachineId) {
      return (
        <span className="min-w-0 truncate px-1.5 text-xs font-medium text-muted-foreground">
          On your machine
        </span>
      );
    }
    if (
      debugBrowserSessionId &&
      debugStream &&
      debugStream.browserSessionId === debugBrowserSessionId &&
      debugStream.state !== "connecting"
    ) {
      return (
        <BrowserLiveStatus
          state={browserLive ? "live" : debugStream.state}
          stoppedHint="Use ⋯ → Reconnect stream or Restart browser"
        />
      );
    }
    return debugBrowserSessionId || loadingBrowser ? (
      <BrowserLiveStatus
        state="starting"
        startingLabel={
          debugReconnecting ? "Reconnecting…" : "Starting browser…"
        }
      />
    ) : null;
  }

  // Sitting beside the inspected run's replay pills, a pulsing "Live" reads as
  // the run's own status. Once that run is over this view is the debug browser
  // — a surface the run left behind — so it has to say so.
  const finishedRun = visuals.finalized;
  // Ember's pin, or a debug session that now names the run's browser, puts a finished run's own browser on Live.
  const showsRunBrowser =
    liveSurface === "run" || (finishedRun && runInDebugSession);
  const liveLabel = showsRunBrowser
    ? finishedRun
      ? "Live browser"
      : "Live"
    : liveSurface === "selected"
      ? "Your browser"
      : finishedRun
        ? "Debug browser"
        : emberBrowserFocused
          ? "Ember browser"
          : "Live";
  const showsDebugBrowserAfterRun =
    finishedRun && !showsRunBrowser && liveSurface !== "selected";
  const showsBlockResult = visuals.blockResult !== null;

  const liveTitle = showsDebugBrowserAfterRun
    ? runBrowserClosed
      ? FINISHED_RUN_BROWSER_LABEL
      : FINISHED_RUN_STUDIO_BROWSER_LABEL
    : finishedRun && showsRunBrowser
      ? FINISHED_RUN_OWN_BROWSER_LABEL
      : undefined;
  const frame =
    view !== "live" ||
    finishedRun ||
    visuals.scrubbing ||
    (visuals.running && visuals.blockResult?.frame?.always)
      ? visuals.blockResult?.frame
      : undefined;
  const entries = [
    frame
      ? {
          value: "result" as const,
          label: "Result",
          title: undefined,
          icon: <TableIcon className="size-3" />,
        }
      : null,
    frame && visuals.blockResult?.script && !visuals.blockResult.view?.failed
      ? {
          value: "code" as const,
          label: "Code",
          title: undefined,
          icon: <CodeIcon className="size-3" />,
        }
      : null,
    frame?.picture && screenshotsAvailable
      ? {
          value: "screenshots" as const,
          label: frame.picture,
          title: undefined,
          icon: <ImageIcon className="size-3" />,
        }
      : null,
    liveAvailable
      ? {
          value: "live" as const,
          label: liveLabel,
          title: liveTitle,
          icon: showsDebugBrowserAfterRun ? (
            <GlobeIcon className="h-3 w-3" />
          ) : (
            <span className="h-1.5 w-1.5 rounded-full bg-success" />
          ),
        }
      : null,
    recordingAvailable
      ? {
          value: "recording" as const,
          label: "Recording",
          title: undefined,
          icon: <PlayIcon className="h-3 w-3" />,
        }
      : null,
    screenshotsAvailable && !frame
      ? {
          value: "screenshots" as const,
          label: showsBlockResult ? "Outputs" : "Screenshots",
          title: undefined,
          icon: showsBlockResult ? (
            <TableIcon className="h-3 w-3" />
          ) : (
            <ImageIcon className="h-3 w-3" />
          ),
        }
      : null,
  ].filter((entry) => entry !== null);
  // The pane is named after the block then, and one word alone is no switch.
  const onlyBlockResult = showsBlockResult && entries.length === 1;
  if (entries.length === 0 || onlyBlockResult) return null;
  return (
    <>
      <PaneHeaderDivider />
      {/* Selection goes through each tab's click, so re-picking the shown view still
          pins it; manual activation keeps focus alone from switching views. */}
      <Tabs
        value={view}
        activationMode="manual"
        // Shrinks (and scrolls) before the pane title does, as the Run pane's tabs do.
        // A block's name in the title can be long, so it is cut first.
        className={cn(
          "min-w-0",
          showsBlockResult ? "shrink-0" : "shrink-[999]",
        )}
      >
        <TabsList
          ref={tabsListRef}
          aria-label={showsComputer ? "Computer view" : "Browser view"}
          className={cn(
            "h-7 max-w-full justify-start gap-0.5 overflow-x-auto bg-transparent p-0 [scrollbar-width:none]",
            scrollFadeClass(edges),
          )}
        >
          {entries.map((entry) => (
            <TabsTrigger
              key={entry.value}
              value={entry.value}
              title={entry.title ?? (compact ? entry.label : undefined)}
              aria-label={entry.label}
              onClick={() => setView(entry.value)}
              className={PANE_TAB_TRIGGER_CLASS}
            >
              {compact ? entry.icon : entry.label}
            </TabsTrigger>
          ))}
        </TabsList>
      </Tabs>
    </>
  );
}

export function BrowserPaneActions() {
  const workflowPermanentId = useWorkflowPermanentId();
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const {
    debugBrowserSessionId: browserSessionId,
    debugMachineId,
    liveSurface,
  } = useBrowserPaneView();
  const { debugBrowserTarget: DebugBrowserTarget } = usePageSlots();
  const switchBrowser = useSwitchDebugBrowser();
  // Moving the browser ends it, so a running block keeps it where it is.
  const blockRunning = useExecutingBlockRun({ includePaused: true });
  // These act on the debug browser; while the pane shows anything else they'd
  // hit an invisible session, so the ⋯ menu's session actions are hidden.
  const debugHidden = liveSurface !== "debug";
  const reload = useStudioBrowserStore((s) => s.reload);
  const [confirmRestart, setConfirmRestart] = useState(false);
  const moreActionsRef = useRef<HTMLButtonElement>(null);

  const cycleBrowser = useMutation({
    mutationKey: ["cycleBrowser"],
    mutationFn: async (workflowId: string) => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      // A restart stays where the browser is.
      return client.post<DebugSessionApiResponse>(
        `/debug-session/${workflowId}/new`,
        undefined,
        debugMachineId
          ? { params: { desktop_machine_id: debugMachineId } }
          : undefined,
      );
    },
    onSuccess: (response) => {
      adoptDebugSession(queryClient, workflowPermanentId, response.data);
      setConfirmRestart(false);
      toast({
        variant: "success",
        title: "Browser restarted",
        description: "A fresh browser is starting.",
      });
    },
    onError: (error: AxiosError) => {
      toast({
        variant: "destructive",
        title: "Failed to restart browser",
        description: error.message,
      });
    },
  });

  const openInNewTab = () => {
    if (!browserSessionId) {
      return;
    }
    window.open(
      `${window.location.origin}/browser-session/${browserSessionId}`,
      "_blank",
      "noopener",
    );
  };

  return (
    <>
      {browserSessionId && !debugHidden ? (
        <DropdownMenu>
          <ControlTooltip content="More browser actions">
            <DropdownMenuTrigger asChild>
              <button
                ref={moreActionsRef}
                type="button"
                aria-label="More browser actions"
                className={PANE_HEADER_ICON_BUTTON_CLASS}
              >
                <DotsHorizontalIcon className="h-3.5 w-3.5" />
              </button>
            </DropdownMenuTrigger>
          </ControlTooltip>
          <DropdownMenuContent align="end" sideOffset={6} className="min-w-44">
            {debugMachineId ? null : (
              <DropdownMenuItem
                onSelect={reload}
                className={cn(MENU_ITEM_CLASS, "text-muted-foreground")}
              >
                <ReloadIcon className="h-3.5 w-3.5" />
                Reconnect stream
              </DropdownMenuItem>
            )}
            {debugMachineId ? null : (
              <DropdownMenuItem
                onSelect={openInNewTab}
                className={cn(MENU_ITEM_CLASS, "text-muted-foreground")}
              >
                <OpenInNewWindowIcon className="h-3.5 w-3.5" />
                Open in new tab
              </DropdownMenuItem>
            )}
            {workflowPermanentId && DebugBrowserTarget ? (
              <DebugBrowserTarget
                machineId={debugMachineId}
                onPick={(machineId) => switchBrowser.mutate(machineId)}
                disabled={
                  switchBrowser.isPending ||
                  cycleBrowser.isPending ||
                  blockRunning
                }
              />
            ) : null}
            {workflowPermanentId ? (
              <>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                  // Defer so the dialog's focus trap doesn't mount while the
                  // closing menu's trap is still live; the two fight over focus.
                  onSelect={() => setTimeout(() => setConfirmRestart(true), 0)}
                  className={cn(
                    MENU_ITEM_CLASS,
                    "text-destructive-text focus:bg-destructive/10 focus:text-destructive-text",
                  )}
                >
                  <PowerIcon className="h-3.5 w-3.5" />
                  Restart browser…
                </DropdownMenuItem>
              </>
            ) : null}
          </DropdownMenuContent>
        </DropdownMenu>
      ) : null}
      <Dialog
        open={confirmRestart}
        onOpenChange={(open) => {
          if (!open && cycleBrowser.isPending) {
            return;
          }
          setConfirmRestart(open);
        }}
      >
        <DialogContent
          // Opened from the menu, so the dialog has no trigger of its own to
          // hand focus back to; return it to the ⋯ that led here.
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            moreActionsRef.current?.focus();
          }}
        >
          <DialogHeader>
            <DialogTitle>Restart this browser?</DialogTitle>
            <DialogDescription>
              This ends the current browser and starts a fresh one. Anything in
              progress here will stop.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <DialogClose asChild>
              <Button variant="secondary" disabled={cycleBrowser.isPending}>
                Cancel
              </Button>
            </DialogClose>
            <Button
              variant="destructive"
              disabled={!workflowPermanentId || cycleBrowser.isPending}
              onClick={() =>
                workflowPermanentId && cycleBrowser.mutate(workflowPermanentId)
              }
            >
              {cycleBrowser.isPending ? (
                <>
                  <ReloadIcon className="mr-2 size-4 animate-spin" />
                  Restarting…
                </>
              ) : (
                "Restart"
              )}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
