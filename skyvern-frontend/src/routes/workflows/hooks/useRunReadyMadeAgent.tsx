import { useQueryClient } from "@tanstack/react-query";
import { nanoid } from "nanoid";
import { usePostHog } from "posthog-js/react";
import { useRef } from "react";
import { Link, useNavigate } from "react-router-dom";

import { getClient } from "@/api/AxiosClient";
import { ProxyLocation, type WorkflowRunApiResponse } from "@/api/types";
import { ToastAction } from "@/components/ui/toast";
import { toast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useWorkflowStudioEnabled } from "@/hooks/useWorkflowStudioEnabled";
import { withRedactedExamples } from "@/routes/discover/templateCatalog";
import { getErrorDetail } from "@/util/getErrorDetail";

import { getInitialParameters } from "../editor/utils";
import { convert } from "../editor/workflowEditorUtils";
import { workflowEditorPath } from "../studioNavigation";
import { opensSamplePage, TEMPLATE_VIA } from "../templateGuidance";
import type {
  WorkflowApiResponse,
  WorkflowParameterSensitivity,
} from "../types/workflowTypes";
import { isSecretInput } from "../workflowRun/secretMarkers";
import { useCreateWorkflowMutation } from "./useCreateWorkflowMutation";

type Values = Record<string, unknown>;
// How hidden each input was on the page when "Run agent" was pressed.
export type Marks = Record<string, WorkflowParameterSensitivity | undefined>;

// What was typed into a hidden input is never stored and stays as hidden as it was, whatever the agent has made of that
// input since.
function withValues(
  agent: WorkflowApiResponse,
  values: Values,
  marks: Marks,
): WorkflowApiResponse {
  return {
    ...agent,
    workflow_definition: {
      ...agent.workflow_definition,
      parameters: agent.workflow_definition.parameters.map((parameter) => {
        const value = values[parameter.key];
        const mark = marks[parameter.key];
        const wasHidden = isSecretInput({ sensitivity: mark });
        if (parameter.parameter_type === "credential" && value && !wasHidden) {
          return { ...parameter, credential_id: String(value) };
        }
        if (parameter.parameter_type !== "workflow") return parameter;
        if (isSecretInput(parameter) || wasHidden) {
          return {
            ...parameter,
            sensitivity: [parameter.sensitivity, mark].includes("secret")
              ? "secret"
              : "redacted",
            // Our example was not typed: unchanged, it goes into the copy.
            default_value:
              parameter.default_value === "" ||
              parameter.default_value === value
                ? parameter.default_value
                : null,
          };
        }
        return parameter.key in values
          ? { ...parameter, default_value: value }
          : parameter;
      }),
    },
  };
}

// A login that is part of the agent is no input of its run.
function inputsOf(agent: WorkflowApiResponse, values: Values): Values {
  return Object.fromEntries(
    agent.workflow_definition.parameters
      .filter((parameter) => parameter.parameter_type === "workflow")
      .map(({ key }) => [key, values[key]]),
  );
}

// Copies whose first run got no answer, with what it was asked for: it may have started.
const unansweredRuns = new Map<string, string>();

// A version holds every value, except those that were typed into its hidden inputs.
function asked(agent: WorkflowApiResponse, values: Values): string {
  const hidden = agent.workflow_definition.parameters.flatMap((parameter) =>
    parameter.parameter_type === "workflow" && isSecretInput(parameter)
      ? [values[parameter.key] ?? parameter.default_value]
      : [],
  );
  return JSON.stringify([agent.version, hidden]);
}

// The page of a press, and its place in the browser's history: another one may stand there by the time of the answer.
export function placeInHistory(): string {
  return `${window.history.state?.idx} ${window.location.pathname}`;
}

function refused(error: unknown) {
  toast({
    variant: "destructive",
    title: "Failed to start agent run",
    description: getErrorDetail(error),
  });
}

export function useRunReadyMadeAgent() {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const postHog = usePostHog();
  const navigate = useNavigate();
  const studioEnabled = useWorkflowStudioEnabled();
  const { mutateAsync: createCopy } = useCreateWorkflowMutation();
  const pendingCopy = useRef<{ yaml: string; key: string } | null>(null);

  const start = async (agent: WorkflowApiResponse, values: Values) => {
    const client = await getClient(credentialGetter);
    const { data } = await client.post<{ workflow_run_id: string }>(
      `/workflows/${agent.workflow_permanent_id}/run`,
      {
        data: inputsOf(agent, values),
        proxy_location: agent.proxy_location ?? ProxyLocation.Residential,
        max_screenshot_scrolls: agent.max_screenshot_scrolls ?? undefined,
      },
    );
    return data.workflow_run_id;
  };

  // Only a fresh copy has no earlier run that could be mistaken for this one. The newest run comes first.
  const firstRunOf = async (copy: WorkflowApiResponse) => {
    const client = await getClient(credentialGetter);
    const { data } = await client.get<WorkflowRunApiResponse[]>(
      `/workflows/${copy.workflow_permanent_id}/runs`,
      { params: { page_size: 100 } },
    );
    return data[data.length - 1]?.workflow_run_id;
  };

  const startFirstRun = async (copy: WorkflowApiResponse, values: Values) => {
    try {
      return await start(copy, values);
    } catch (error) {
      const status = (error as { response?: { status?: number } } | null)
        ?.response?.status;
      if (status !== undefined && status < 500) throw error;
      for (let attempt = 0; attempt < 5; attempt++) {
        if (attempt) await new Promise((resolve) => setTimeout(resolve, 1000));
        try {
          const runId = await firstRunOf(copy);
          if (runId) return runId;
        } catch {
          // A failed lookup says nothing about whether the run started.
        }
      }
      unansweredRuns.set(copy.workflow_permanent_id, asked(copy, values));
      throw error;
    }
  };

  const cardPath = (copy: WorkflowApiResponse) =>
    workflowEditorPath(
      copy.workflow_permanent_id,
      studioEnabled,
      `?via=${TEMPLATE_VIA}`,
    );

  const openRun = (
    agent: WorkflowApiResponse,
    runId: string,
    pressedOn: string,
    templateId?: string,
  ) => {
    postHog.capture("workflow.run.started", {
      org_id: agent.organization_id,
      workflow_permanent_id: agent.workflow_permanent_id,
      via: "inputs_card",
      template_id: templateId,
    });
    void queryClient.invalidateQueries({ queryKey: ["workflows"] });
    void queryClient.invalidateQueries({ queryKey: ["workflowRuns"] });
    void queryClient.invalidateQueries({ queryKey: ["runs"] });
    if (placeInHistory() !== pressedOn) {
      toast({
        variant: "success",
        title: "Agent run started",
        description: "The agent run has been started successfully",
        action: (
          <ToastAction altText="View run" asChild>
            <Link to={`/runs/${runId}`}>View run</Link>
          </ToastAction>
        ),
      });
      return;
    }
    // "Back" from the run opens the copy with its card. A router navigation right before the next one
    // would be cancelled.
    window.history.replaceState(window.history.state, "", cardPath(agent));
    navigate(`/runs/${runId}`);
  };

  const run = async (
    agent: WorkflowApiResponse,
    values: Values,
    pressedOn: string,
  ) => {
    const id = agent.workflow_permanent_id;
    try {
      const started =
        unansweredRuns.get(id) === asked(agent, values)
          ? await firstRunOf(agent)
          : undefined;
      const runId = started ?? (await start(agent, values));
      unansweredRuns.delete(id);
      openRun(agent, runId, pressedOn);
    } catch (error) {
      refused(error);
    }
  };

  const copyAndRun = async (
    original: WorkflowApiResponse,
    values: Values,
    pressedOn: string,
    marks: Marks,
  ) => {
    // Our examples go along only to our sample page, also if somebody left them next to a website of their own.
    const withoutExamples = withValues(original, values, marks);
    const agent = opensSamplePage(getInitialParameters(withoutExamples))
      ? withValues(withRedactedExamples(original), values, marks)
      : withoutExamples;
    await createCopy({
      ...convert(agent, { asNewWorkflow: true }),
      mask_secrets: true,
      _save: async (yaml) => {
        const client = await getClient(credentialGetter, "sans-api-v1");
        if (pendingCopy.current?.yaml !== yaml) {
          pendingCopy.current = { yaml, key: nanoid() };
        }
        const { data: copy } = await client.post<WorkflowApiResponse>(
          "/workflows",
          { yaml_definition: yaml },
          { headers: { "Idempotency-Key": pendingCopy.current.key } },
        );
        pendingCopy.current = null;
        void queryClient.invalidateQueries({ queryKey: ["folders"] });
        void queryClient.invalidateQueries({ queryKey: ["userOnboarding"] });
        try {
          const runId = await startFirstRun(copy, values);
          openRun(copy, runId, pressedOn, original.workflow_permanent_id);
        } catch (error) {
          refused(error);
          void queryClient.invalidateQueries({ queryKey: ["workflows"] });
          // Without a connection the page of the copy would stay empty. Stale, so that it still loads.
          queryClient.setQueryData(
            ["workflow", copy.workflow_permanent_id],
            copy,
            { updatedAt: 0 },
          );
          if (placeInHistory() === pressedOn) {
            navigate(cardPath(copy), { replace: true });
          }
        }
        return null;
      },
    });
  };

  return { run, copyAndRun };
}
