import { isAxiosError } from "axios";
import { useLayoutEffect, useMemo, useState } from "react";

import type { WorkflowRunStatusApiResponseWithWorkflow } from "@/api/types";
import { useHasCapability, usePageSlots } from "@/store/PageSlots";

import { useCredentialQuery } from "../hooks/useCredentialQuery";
import { useWorkflowQuery } from "../hooks/useWorkflowQuery";
import { useWorkflowRunByIdQuery } from "../hooks/useWorkflowRunQuery";
import { useWorkflowSchedulesQuery } from "../hooks/useWorkflowSchedulesQuery";
import {
  accountsForm,
  testedCredentialInput,
  type AccountsForm,
} from "./cards/nextStepAccounts";
import { withSavedWorkflow } from "./cards/nextStepInputs";
import { canStillRun } from "./cards/nextStepSchedule";
import type { NextStep, WorkedTurn } from "./nextStep";

export type NextStepCardData = Readonly<{
  turnId: string;
  step: NextStep;
  run: WorkflowRunStatusApiResponseWithWorkflow;
  form: AccountsForm | null;
  canSchedule: boolean;
  canAddEmail: boolean;
  hasSchedule: boolean;
  hasEmailTrigger: boolean;
}>;

const NO_TRIGGERS = {
  count: 0,
  hasEmailTrigger: false,
  canAddEmail: false,
  fresh: true,
};

function useNoTriggers() {
  return NO_TRIGGERS;
}

function schedulesUnavailable(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 501;
}

export function useNextStepCard(
  turn: WorkedTurn,
  workflowPermanentId: string,
  remembered: boolean,
): NextStepCardData | null {
  const { useNextStepTriggers = useNoTriggers } = usePageSlots();
  const mayCreateSchedule = useHasCapability("workflow_schedule.create");
  const schedules = useWorkflowSchedulesQuery({ staleTime: 0 });
  const triggers = useNextStepTriggers(workflowPermanentId);
  const saved = useWorkflowQuery({ workflowPermanentId, staleTime: 0 });
  const { data: tested } = useWorkflowRunByIdQuery(turn.runId, true);
  const workflow = saved.data;
  const hasSecret = workflow?.workflow_definition.parameters.some(
    (input) =>
      input.parameter_type === "workflow" && input.sensitivity === "secret",
  );
  const excluded =
    hasSecret ||
    (workflow && workflow.workflow_permanent_id !== workflowPermanentId) ||
    (tested && tested.workflow.workflow_permanent_id !== workflowPermanentId);
  const run = useMemo(
    () =>
      workflow && tested && !excluded
        ? withSavedWorkflow(tested, workflow)
        : null,
    [workflow, tested, excluded],
  );

  const input = run && testedCredentialInput(run);
  const id = run && input ? String(run.parameters[input.key]) : undefined;
  const credential = useCredentialQuery(id, { retry: false, staleTime: 0 });
  const testedIsLogin = credential.data?.credential_type === "password";
  // Without its type, the tested credential cannot tell a list of logins from a list of values.
  const knowsForm = !id || !!credential.data;
  const listed = !schedulesUnavailable(schedules.error);
  const hasSchedule = listed && !!schedules.data?.some(canStillRun);
  const canSchedule = hasSchedule || (listed && mayCreateSchedule);
  const ready =
    saved.isSuccess &&
    !saved.isFetching &&
    !!triggers &&
    (!listed || !!schedules.data) &&
    !credential.isLoading &&
    (remembered ||
      (saved.fetchStatus === "idle" &&
        credential.fetchStatus === "idle" &&
        schedules.fetchStatus === "idle" &&
        (!listed || schedules.isSuccess) &&
        !hasSchedule &&
        triggers.fresh &&
        triggers.count === 0));

  const { turnId, step } = turn;
  const canAddEmail = triggers?.canAddEmail ?? false;
  const hasEmailTrigger = triggers?.hasEmailTrigger ?? false;
  const live = useMemo(
    () =>
      ready && run
        ? {
            turnId,
            step,
            run,
            form: knowsForm ? accountsForm(run, testedIsLogin) : null,
            canSchedule,
            canAddEmail,
            hasSchedule,
            hasEmailTrigger,
          }
        : null,
    [
      ready,
      turnId,
      step,
      run,
      knowsForm,
      testedIsLogin,
      canSchedule,
      canAddEmail,
      hasSchedule,
      hasEmailTrigger,
    ],
  );
  // Keep edits mounted when a retry briefly clears a list's data.
  const [last, setLast] = useState(live);
  useLayoutEffect(() => {
    if (live || excluded) setLast(live);
  }, [live, excluded]);
  if (live || excluded || !remembered) return live;
  return last?.turnId === turnId &&
    last.run.workflow_run_id === turn.runId &&
    last.run.workflow.workflow_permanent_id === workflowPermanentId
    ? last
    : null;
}
