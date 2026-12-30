import { VerificationCodeBanner } from "@/components/VerificationCodeBanner";
import { statusIsFinalized } from "@/routes/tasks/types";
import { useWorkflowRunWithWorkflowQuery } from "../hooks/useWorkflowRunWithWorkflowQuery";
import { useQueryClient } from "@tanstack/react-query";

function WorkflowRunVerificationCodeForm({
  workflowRunId,
}: {
  workflowRunId?: string;
} = {}) {
  const queryClient = useQueryClient();
  const { data: workflowRun } = useWorkflowRunWithWorkflowQuery(
    workflowRunId ? { workflowRunId } : undefined,
  );

  const isRunFinalized = workflowRun ? statusIsFinalized(workflowRun) : false;
  const isWaitingForCode =
    !isRunFinalized && (workflowRun?.waiting_for_verification_code ?? false);

  return (
    <VerificationCodeBanner
      isWaitingForCode={isWaitingForCode}
      pollingStartedAt={
        workflowRun?.verification_code_polling_started_at ?? null
      }
      label={`"${workflowRun?.workflow?.title ?? "Run"}"`}
      notificationTag={`2fa-required-${workflowRun?.workflow_run_id}`}
      defaultIdentifier={workflowRun?.verification_code_identifier ?? null}
      defaultWorkflowRunId={workflowRun?.workflow_run_id}
      defaultWorkflowId={workflowRun?.workflow?.workflow_permanent_id}
      onCodeSent={() =>
        queryClient.invalidateQueries({ queryKey: ["workflowRun"] })
      }
    />
  );
}

export { WorkflowRunVerificationCodeForm };
