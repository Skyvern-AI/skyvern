import { useQueryClient, useMutation } from "@tanstack/react-query";
import { WorkflowCreateYAMLRequest } from "../types/workflowYamlTypes";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { getClient } from "@/api/AxiosClient";
import { useNavigate } from "react-router-dom";
import { useCallback, useRef } from "react";
import { WorkflowApiResponse } from "../types/workflowTypes";
import { toast } from "@/components/ui/use-toast";
import { OnboardingTelemetry } from "@/util/onboarding/OnboardingTelemetry";
import { useWorkflowStudioEnabled } from "@/hooks/useWorkflowStudioEnabled";
import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { DISABLE_LEGACY_ENGINES_FLAG } from "@/util/featureFlags";
import { dropLegacyEnginesFromYaml } from "../importWorkflowYaml";
import { toBackendYaml } from "@/util/backendYaml";
import { workflowEditorPath } from "../studioNavigation";
import axios from "axios";
import { HomeTelemetry, type AgentCreationAttempt } from "@/util/homeTelemetry";

type CreateWorkflowInput = WorkflowCreateYAMLRequest & {
  // Becomes ?via=, which marks the studio entry as a create (StudioPaneDefaults);
  // without it the new agent opens with the Edit panes.
  _via?: string;
  _agentCreationAttempt?: AgentCreationAttempt;
  // Shown once the agent exists, in one toast with any engine reset, since only one toast shows at a time.
  _note?: { title: string; description: string };
  // Saves the agent another way than POST /workflows. Resolves to the new agent's ID, or null when there is
  // nothing to open.
  _save?: (yaml: string) => Promise<string | null>;
};

type UseCreateWorkflowMutationOptions = {
  onCreated?: () => void;
};

function hasWorkflowShape(data: unknown): data is WorkflowApiResponse {
  if (typeof data !== "object" || data === null) {
    return false;
  }
  const candidate = data as Partial<WorkflowApiResponse>;
  const definition = candidate.workflow_definition;
  return (
    typeof candidate.workflow_permanent_id === "string" &&
    typeof definition === "object" &&
    definition !== null &&
    Array.isArray(definition.blocks)
  );
}

function getCreateWorkflowErrorMessage(error: unknown) {
  if (axios.isAxiosError(error)) {
    const detail = error.response?.data?.detail;
    if (typeof detail === "string") {
      return detail;
    }
    return error.message;
  }

  if (error instanceof Error) {
    return error.message;
  }

  return "Please try again.";
}

function useCreateWorkflowMutation({
  onCreated,
}: UseCreateWorkflowMutationOptions = {}) {
  const queryClient = useQueryClient();
  const credentialGetter = useCredentialGetter();
  const navigate = useNavigate();
  const studioEnabled = useWorkflowStudioEnabled();
  const legacyEnginesDisabled =
    useFeatureFlag(DISABLE_LEGACY_ENGINES_FLAG) === true;
  // isPending only flips after a re-render, so a double click sends two POSTs without this ref.
  const inFlight = useRef(false);
  const mutation = useMutation({
    mutationFn: async (input: CreateWorkflowInput) => {
      const {
        _via: _,
        _agentCreationAttempt: __,
        _note: ___,
        _save: save,
        ...workflow
      } = input;
      void _;
      void __;
      void ___;
      const { yaml, strippedLegacyEngines } = legacyEnginesDisabled
        ? dropLegacyEnginesFromYaml(toBackendYaml(workflow))
        : { yaml: toBackendYaml(workflow), strippedLegacyEngines: false };
      if (save) {
        return { createdId: await save(yaml), strippedLegacyEngines };
      }
      const client = await getClient(credentialGetter);
      const response = await client.post<string, { data: WorkflowApiResponse }>(
        "/workflows",
        yaml,
        {
          headers: {
            "Content-Type": "text/plain",
          },
        },
      );
      if (!hasWorkflowShape(response.data)) {
        throw new Error("The server returned an invalid workflow response.");
      }
      return {
        createdId: response.data.workflow_permanent_id,
        strippedLegacyEngines,
      };
    },
    onSuccess: ({ createdId, strippedLegacyEngines }, variables) => {
      if (createdId === null) return;
      const reset = strippedLegacyEngines
        ? "Legacy engine settings were reset to Default."
        : undefined;
      const note = variables._note;
      if (note || reset) {
        toast({
          title: note?.title ?? reset,
          description: note
            ? [note.description, reset].filter(Boolean).join(" ")
            : undefined,
        });
      }
      if (variables._agentCreationAttempt) {
        HomeTelemetry.agentCreationSucceeded(
          variables._agentCreationAttempt,
          createdId,
        );
      }
      onCreated?.();
      queryClient.invalidateQueries({
        queryKey: ["workflows"],
      });
      queryClient.invalidateQueries({
        queryKey: ["folders"],
      });
      queryClient.invalidateQueries({
        queryKey: ["userOnboarding"],
      });
      const via = variables._via;
      // Emit completion here rather than in the caller's mutate-level onSuccess:
      // this navigation unmounts the onboarding modal, and React Query skips
      // mutate-level callbacks once their observer unmounts.
      if (via === "onboarding_template") {
        OnboardingTelemetry.flowCompleted("discover");
      }
      const search = via ? `?via=${encodeURIComponent(via)}` : "";
      navigate(workflowEditorPath(createdId, studioEnabled, search));
    },
    onError: (error, variables) => {
      if (variables._agentCreationAttempt) {
        HomeTelemetry.agentCreationFailed(
          variables._agentCreationAttempt,
          error,
        );
      }
      toast({
        variant: "destructive",
        title: "Could not create agent",
        description: getCreateWorkflowErrorMessage(error),
      });
    },
    onSettled: () => {
      inFlight.current = false;
    },
  });
  const { mutate } = mutation;
  const guardedMutate = useCallback<typeof mutate>(
    (variables, options) => {
      if (inFlight.current) return;
      inFlight.current = true;
      mutate(variables, options);
    },
    [mutate],
  );
  return { ...mutation, mutate: guardedMutate };
}

export { useCreateWorkflowMutation };
