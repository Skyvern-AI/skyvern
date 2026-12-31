import { useCallback, useEffect, useMemo, useState } from "react";
import { create } from "zustand";
import posthog from "posthog-js";
import {
  useLocation,
  useNavigate,
  type NavigateOptions,
} from "react-router-dom";

import { EMBER_EVENTS } from "@/routes/workflows/ember/emberEvents";
import { useActiveOrgId } from "@/store/ActiveOrgContext";
import { usePageSlots } from "@/store/PageSlots";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useWorkflowDocEditorFlag } from "@/hooks/useWorkflowDocEditorFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { useTriggerFocusStore } from "@/store/TriggerFocusStore";
import { useWorkflowPresentationStore } from "@/store/WorkflowPresentationStore";
import {
  commitYamlDraft,
  useWorkflowYamlEditorStore,
} from "@/store/WorkflowYamlEditorStore";

import { liveLocationState, liveSearch } from "./liveSearch";
import {
  panesWithoutDeletedBlocked,
  resolveOpenPanes,
  searchWithRunReference,
  STUDIO_PANE_IDS,
  toReadableSearch,
  togglePane as togglePaneIn,
  withPaneClosed,
  withPaneOpen,
  type StudioPaneId,
} from "./panes";
import { SELECTED_BLOCK_SEARCH_PARAM } from "../editor/hooks/useSelectedBlockUrlSync";
import { useStudioPaneDefaults } from "./StudioPaneDefaultsContext";
import { useStudioRunId } from "./useStudioRunId";
import { useStudioRunsProbe } from "./useStudioRunSignals";
import {
  useStudioGlobalWorkflow,
  useStudioShellContext,
  useStudioWorkflowDeletedAt,
} from "./StudioShellContext";
import { useWorkflowPermanentId } from "../WorkflowPermanentIdContext";

type ApplyPanesOptions = Pick<NavigateOptions, "state"> & {
  selectedBlockLabel?: string | null;
};

// Old links ask for the Triggers pane; where it is gone, they open the Editor, whose Doc holds triggers now.
function withRetiredTriggersInEditor(
  panes: readonly StudioPaneId[],
  inDoc: boolean,
): StudioPaneId[] {
  if (!inDoc || !panes.includes("triggers")) return [...panes];
  const mapped = panes.map(
    (id): StudioPaneId => (id === "triggers" ? "editor" : id),
  );
  return mapped.filter((id, index) => mapped.indexOf(id) === index);
}

const PANE_IDS_WITHOUT_TRIGGERS = STUDIO_PANE_IDS.filter(
  (id) => id !== "triggers",
);

// Never a deleted or global (read-only) agent, nor one whose global status is still loading.
function useAgentChangeable(): boolean {
  const workflowDeleted = useStudioWorkflowDeletedAt() !== null;
  const globalWorkflow = useStudioGlobalWorkflow();
  return !workflowDeleted && globalWorkflow === false;
}

// Where the build fills the Doc's Starts when section (Cloud), triggers live in the Doc.
export function useDocShowsTriggers(): boolean {
  const hasSlot = Boolean(usePageSlots().workflowDocStartsWhen);
  const updated =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === true;
  const docEnabled = useWorkflowDocEditorFlag();
  return hasSlot && updated && docEnabled;
}

// The Triggers pane only exists where the build provides it (Cloud) and the
// Doc does not show triggers, and only for a changeable agent.
export function useStudioPaneIds(): readonly StudioPaneId[] {
  const hasTriggers = Boolean(usePageSlots().workflowTriggersPanel);
  const inDoc = useDocShowsTriggers();
  const changeable = useAgentChangeable();
  return hasTriggers && !inDoc && changeable
    ? STUDIO_PANE_IDS
    : PANE_IDS_WITHOUT_TRIGGERS;
}

// Agents seen with a run this session; Past Runs never leaves one once shown.
export const useAgentsWithRunsStore = create<Record<string, true>>(() => ({}));

// Past Runs waits for the agent's first run: it shows once a run is known (now or earlier this session),
// a run is open in the URL, or the runs probe fails.
export function useStudioAvailablePaneIds(): readonly StudioPaneId[] {
  const paneIds = useStudioPaneIds();
  const runId = useStudioRunId();
  const workflowPermanentId = useWorkflowPermanentId();
  const activeOrgId = useActiveOrgId();
  const agentKey = workflowPermanentId
    ? `${activeOrgId ?? ""}:${workflowPermanentId}`
    : undefined;
  const { knownHasRuns, probeFailed } = useStudioRunsProbe();
  const seenWithRuns = useAgentsWithRunsStore((agents) =>
    agentKey ? agents[agentKey] === true : false,
  );
  const hasRun = Boolean(runId) || knownHasRuns === true;
  useEffect(() => {
    if (hasRun && agentKey && !seenWithRuns)
      useAgentsWithRunsStore.setState({ [agentKey]: true });
  }, [hasRun, agentKey, seenWithRuns]);
  // Once shown in this mount it stays, so a retry that finds no runs cannot close an open Past Runs list.
  const [shownFor, setShownFor] = useState<string | null>(null);
  const hideByRuns = !hasRun && !seenWithRuns && !probeFailed;
  useEffect(() => {
    if (!hideByRuns && workflowPermanentId && shownFor !== workflowPermanentId)
      setShownFor(workflowPermanentId);
  }, [hideByRuns, workflowPermanentId, shownFor]);
  const hidePastRuns = hideByRuns && shownFor !== workflowPermanentId;
  return hidePastRuns ? paneIds.filter((id) => id !== "overview") : paneIds;
}

// Shows an agent's triggers: one trigger's detail, or the add menu for null.
export function useOpenTriggers() {
  const docShowsTriggers = useDocShowsTriggers();
  const changeable = useAgentChangeable();
  const paneAvailable = useStudioPaneIds().includes("triggers");
  const { openPane } = useStudioPanes();
  const inDoc = docShowsTriggers && changeable;
  return {
    available: inDoc || paneAvailable,
    inDoc,
    open: (triggerId: string | null) => {
      const requestFocus = () =>
        useTriggerFocusStore.setState({
          triggerId,
          workflowPermanentId: null,
          request: Date.now(),
        });
      if (!inDoc) {
        requestFocus();
        openPane("triggers");
        return;
      }
      const showInDoc = () => {
        requestFocus();
        useWorkflowPresentationStore.getState().setPresentation("doc");
        openPane("editor");
      };
      // The Doc can't mount over YAML; a draft that fails to commit keeps YAML open with its error.
      if (!useWorkflowYamlEditorStore.getState().active) return showInDoc();
      void commitYamlDraft(false).then((committed) => {
        if (committed) showInDoc();
      });
    },
  };
}

export function useStudioPanes() {
  const location = useLocation();
  const navigate = useNavigate();
  const workflowPermanentId = useWorkflowPermanentId();
  const studioRunId = useStudioRunId();
  const {
    isStudio,
    panes: currentPanes,
    getPanes,
    updatePanes,
    preserveNextEntry,
  } = useStudioPaneDefaults();
  const workflowDeleted = useStudioWorkflowDeletedAt() !== null;
  const paneIds = useStudioPaneIds();
  const inDoc = useDocShowsTriggers();
  const { organizationId, restoreExpandedPane, showPane } =
    useStudioShellContext();
  const panes = useMemo(() => {
    const resolved = isStudio
      ? [...currentPanes]
      : resolveOpenPanes(searchWithRunReference(location.search, studioRunId));
    const available = withRetiredTriggersInEditor(resolved, inDoc).filter(
      (id) => paneIds.includes(id),
    );
    return workflowDeleted ? panesWithoutDeletedBlocked(available) : available;
  }, [
    isStudio,
    currentPanes,
    location.search,
    studioRunId,
    workflowDeleted,
    paneIds,
    inDoc,
  ]);
  const resolveLivePanes = useCallback((): StudioPaneId[] => {
    const resolved = isStudio
      ? [...getPanes()]
      : resolveOpenPanes(
          searchWithRunReference(liveSearch(location.search), studioRunId),
        );
    const live = withRetiredTriggersInEditor(resolved, inDoc);
    return workflowDeleted ? panesWithoutDeletedBlocked(live) : live;
  }, [
    isStudio,
    getPanes,
    location.search,
    studioRunId,
    workflowDeleted,
    inDoc,
  ]);

  const applyPanes = useCallback(
    (
      compute: (
        current: StudioPaneId[],
        slots: readonly StudioPaneId[],
      ) => StudioPaneId[],
      options?: ApplyPanesOptions & { byUser?: boolean; layout?: boolean },
    ) => {
      restoreExpandedPane?.();
      updatePanes((stored, slots) => {
        const current = withRetiredTriggersInEditor(stored, inDoc);
        const next = compute(current, slots);
        if (
          !workflowDeleted &&
          !current.includes("ember") &&
          next.includes("ember")
        ) {
          posthog.capture(EMBER_EVENTS.paneOpened, {
            org_id: organizationId,
            workflow_permanent_id: workflowPermanentId,
          });
        }
        return next;
      }, options);
      if (
        !options ||
        (!("state" in options) && options.selectedBlockLabel === undefined)
      )
        return;
      const search = liveSearch(location.search);
      const params = new URLSearchParams(search);
      if (options.selectedBlockLabel === null)
        params.delete(SELECTED_BLOCK_SEARCH_PARAM);
      else if (options.selectedBlockLabel !== undefined)
        params.set(SELECTED_BLOCK_SEARCH_PARAM, options.selectedBlockLabel);
      navigate(
        {
          pathname: location.pathname,
          search: toReadableSearch(params),
          hash: location.hash,
        },
        {
          replace: true,
          state:
            "state" in options
              ? options.state
              : liveLocationState(location.search, location.state),
        },
      );
    },
    [
      restoreExpandedPane,
      updatePanes,
      inDoc,
      workflowDeleted,
      organizationId,
      workflowPermanentId,
      location.search,
      location.pathname,
      location.hash,
      location.state,
      navigate,
    ],
  );

  const togglePane = useCallback(
    (id: StudioPaneId) =>
      applyPanes((current, slots) => togglePaneIn(current, id, slots), {
        byUser: true,
      }),
    [applyPanes],
  );
  // Every caller asks to see the pane, so it comes on screen even when it was
  // already open behind another (phone) or folded into a strip (Doc).
  const openPane = useCallback(
    (id: StudioPaneId, options?: ApplyPanesOptions) => {
      applyPanes((current, slots) => withPaneOpen(current, id, slots), options);
      showPane?.(id);
    },
    [applyPanes, showPane],
  );
  const closePane = useCallback(
    (id: StudioPaneId) =>
      applyPanes((current) => withPaneClosed(current, id), { byUser: true }),
    [applyPanes],
  );
  const setOpenPanes = useCallback(
    (panes: readonly StudioPaneId[], options?: { byUser?: boolean }) =>
      applyPanes(() => [...panes], { ...options, layout: true }),
    [applyPanes],
  );
  const setPanesOrder = useCallback(
    (order: readonly StudioPaneId[]) =>
      applyPanes((current) => {
        const next = order.filter(
          (id, index) => current.includes(id) && order.indexOf(id) === index,
        );
        return [...next, ...current.filter((id) => !next.includes(id))];
      }),
    [applyPanes],
  );
  return {
    panes,
    resolveLivePanes,
    togglePane,
    openPane,
    closePane,
    setOpenPanes,
    setPanesOrder,
    preserveNextEntry,
  };
}
