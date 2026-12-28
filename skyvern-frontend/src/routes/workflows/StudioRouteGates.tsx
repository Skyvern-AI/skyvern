import { useEffect } from "react";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";
import { Navigate, useLocation, useParams } from "react-router-dom";

import { usePageSlots } from "@/store/PageSlots";
import { useTriggerFocusStore } from "@/store/TriggerFocusStore";
import { openNewAgentInDoc } from "@/store/WorkflowPresentationStore";
import { useDocShowsTriggers } from "./studio/useStudioPanes";

import { LegacyBuildRedirect } from "./LegacyBuildRedirect";
import { WorkflowEditor } from "./editor/WorkflowEditor";
import { toReadableSearch } from "./studio/panes";

export function BuildRoute() {
  return <LegacyBuildRedirect />;
}

export function DebugRoute() {
  return <LegacyBuildRedirect />;
}

export function StudioRoute() {
  return <WorkflowEditor />;
}

export function EditRoute() {
  const { workflowPermanentId } = useParams();
  const location = useLocation();
  return (
    <Navigate
      to={`/agents/${workflowPermanentId}/studio${location.search}`}
      state={location.state}
      replace
    />
  );
}

export function TriggersRoute() {
  const { workflowPermanentId } = useParams();
  // Builds without the Triggers pane (on-prem) open the agent's Studio as usual.
  const hasTriggersPane = Boolean(usePageSlots().workflowTriggersPanel);
  const inDoc = useDocShowsTriggers();
  useEffect(() => {
    if (!inDoc || !workflowPermanentId) return;
    // The Studio opens this agent in the Doc, whose Starts when section takes the request and opens its add menu.
    openNewAgentInDoc(workflowPermanentId);
    useTriggerFocusStore.setState({
      triggerId: null,
      workflowPermanentId,
      request: Date.now(),
    });
  }, [inDoc, workflowPermanentId]);
  // Until flags load the Doc's gate reads as off and this would land on the retired pane. This flag comes from
  // the same request as the Doc editor's and settles to false if it fails, so the wait always ends.
  const flagsLoading =
    useFeatureFlag(WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG) === undefined;
  if (hasTriggersPane && flagsLoading) return null;
  return (
    <Navigate
      to={`/agents/${workflowPermanentId}/studio${inDoc ? "?panes=editor" : hasTriggersPane ? "?panes=triggers" : ""}`}
      replace
    />
  );
}

/**
 * Legacy per-agent run URLs now land on the short run URL, where workflow runs
 * render inside the studio.
 */
export function WorkflowRunRoute() {
  const params = useParams();
  const workflowRunId = params.workflowRunId;
  const location = useLocation();

  if (!workflowRunId) {
    return <Navigate to="/runs" replace />;
  }

  const legacySubview = params["*"]?.split("/")[0] || undefined;
  const studioView = legacySubview
    ? {
        overview: "timeline",
        blocks: "timeline",
        output: "outputs",
        parameters: "inputs",
        recording: "recording",
        code: "timeline",
      }[legacySubview]
    : undefined;
  const searchParams = new URLSearchParams(location.search);
  const routedStudioView =
    searchParams.has("active") &&
    (studioView === "outputs" || studioView === "inputs")
      ? "timeline"
      : studioView;
  if (routedStudioView) {
    searchParams.set("view", routedStudioView);
  }

  return (
    <Navigate
      to={{
        pathname: `/runs/${encodeURIComponent(workflowRunId)}`,
        search: toReadableSearch(searchParams),
        hash: location.hash,
      }}
      state={location.state}
      replace
    />
  );
}
