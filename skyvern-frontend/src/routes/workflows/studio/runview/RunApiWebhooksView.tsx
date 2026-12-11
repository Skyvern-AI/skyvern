import { CopyIcon } from "@radix-ui/react-icons";

import { type WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import { copyApiCommand } from "@/components/copyApiCommand";
import { Button } from "@/components/ui/button";
import { WebhookReplayPanel } from "@/components/WebhookReplayDialog";
import { useCopyApiCredential } from "@/hooks/useApiCredential";
import {
  API_KEY_PLACEHOLDER,
  type ApiCommandOptions,
} from "@/util/apiCommands";
import { runsApiBaseUrl } from "@/util/env";

import { type WatchedRunStatuses } from "../../workflowRun/useRunStatusNotifications";
import { WorkflowRunStatusAlert } from "../../workflowRun/WorkflowRunStatusAlert";
import { runIsLogicallyFinal } from "../../workflowRun/runRetryState";

function runApiCommandOptions(
  workflowRun: WorkflowRunStatusApiResponseWithWorkflow,
  apiKey: string | null | undefined,
): ApiCommandOptions {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "x-api-key": apiKey ?? API_KEY_PLACEHOLDER,
  };
  const body: Record<string, unknown> = {
    workflow_id: workflowRun.workflow?.workflow_permanent_id,
    parameters: workflowRun.parameters,
    proxy_location: workflowRun.proxy_location,
  };
  if (workflowRun.max_screenshot_scrolls != null) {
    body.max_screenshot_scrolls = workflowRun.max_screenshot_scrolls;
  }
  if (workflowRun.webhook_callback_url) {
    body.webhook_url = workflowRun.webhook_callback_url;
  }
  return {
    method: "POST",
    url: `${runsApiBaseUrl}/run/workflows`,
    body,
    headers,
  };
}

/**
 * Run pane "API & webhooks" tab: re-run commands, the test-webhook form
 * inline, and the status notifier while the run is in flight.
 */
export function RunApiWebhooksView({
  workflowRun,
  statusUnavailable,
  watchedStatuses,
  onWatchedStatusesChange,
}: {
  workflowRun: WorkflowRunStatusApiResponseWithWorkflow;
  statusUnavailable: boolean;
  watchedStatuses: WatchedRunStatuses;
  onWatchedStatusesChange: (next: WatchedRunStatuses) => void;
}) {
  const copyApiCredential = useCopyApiCredential();
  const finalized = runIsLogicallyFinal(workflowRun);
  // Re-running via API needs the source agent, which a deleted workflow lacks.
  const workflowDeleted = Boolean(workflowRun.workflow?.deleted_at);
  const copyDisabledReason = workflowDeleted
    ? "Unavailable for a deleted agent"
    : null;
  const getOptions = () => runApiCommandOptions(workflowRun, copyApiCredential);

  return (
    <div className="flex flex-col gap-5">
      <section className="flex flex-col gap-2">
        <h3 className="text-xs font-medium text-muted-foreground">
          Re-run via API
        </h3>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={copyDisabledReason !== null}
            onClick={() => void copyApiCommand("cURL", getOptions)}
          >
            <CopyIcon className="mr-2 size-3.5" />
            Copy cURL
          </Button>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={copyDisabledReason !== null}
            onClick={() => void copyApiCommand("PowerShell", getOptions)}
          >
            <CopyIcon className="mr-2 size-3.5" />
            Copy PowerShell
          </Button>
          {copyDisabledReason ? (
            <span className="text-xs text-muted-foreground">
              {copyDisabledReason}
            </span>
          ) : null}
        </div>
      </section>
      {!statusUnavailable && !finalized ? (
        <section className="flex flex-col gap-2">
          <h3 className="text-xs font-medium text-muted-foreground">
            Notifications
          </h3>
          <div>
            <WorkflowRunStatusAlert
              visible
              watched={watchedStatuses}
              onWatchedChange={onWatchedStatusesChange}
            />
          </div>
        </section>
      ) : null}
      <section className="flex flex-col gap-2">
        <h3 className="text-xs font-medium text-muted-foreground">
          Test webhook
        </h3>
        {finalized ? (
          <WebhookReplayPanel
            key={workflowRun.workflow_run_id}
            runId={workflowRun.workflow_run_id}
          />
        ) : (
          <p className="text-sm text-muted-foreground">
            Available when the run finishes.
          </p>
        )}
      </section>
    </div>
  );
}
