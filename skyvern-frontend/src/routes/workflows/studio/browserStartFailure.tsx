import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useState } from "react";
import { isPaymentRequiredError } from "@/api/paymentRequired";
import { Button } from "@/components/ui/button";
import { useWorkflowPermanentId } from "@/routes/workflows/WorkflowPermanentIdContext";
import { useBrowserSessionRateLimit } from "../hooks/useBrowserSessionRateLimit";
import { useDebugSessionQuery } from "../hooks/useDebugSessionQuery";

export type BrowserStartFailure = {
  kind: "credits" | "error";
  retry: () => void;
};

/* eslint-disable react-refresh/only-export-components */
export const BROWSER_START_FAILURE_MESSAGES: Record<
  BrowserStartFailure["kind"],
  string
> = {
  credits:
    "Your organization is out of credits, so the browser can't start; go to Billing to continue.",
  error: "Something went wrong, so the browser can't start; try again.",
};

export function useBrowserStartFailure(): BrowserStartFailure | null {
  const queryClient = useQueryClient();
  const workflowPermanentId = useWorkflowPermanentId();
  const { isRateLimited, resetOnSuccess } =
    useBrowserSessionRateLimit(workflowPermanentId);
  const { data, dataUpdatedAt, error, errorUpdatedAt, refetch } =
    useDebugSessionQuery({
      workflowPermanentId,
      enabled: false,
    });
  const retry = useCallback(() => {
    if (isRateLimited) resetOnSuccess();
    queryClient
      .getQueryCache()
      .find({ queryKey: ["debugSession", workflowPermanentId], exact: true })
      ?.setState({ errorUpdatedAt: 0 });
    void refetch({ cancelRefetch: false });
  }, [
    isRateLimited,
    resetOnSuccess,
    queryClient,
    workflowPermanentId,
    refetch,
  ]);

  // Automatic refetches clear the error when there is no data, but keep the timestamps.
  const [last, setLast] = useState({ workflowPermanentId, error });
  const previousError =
    last.workflowPermanentId === workflowPermanentId ? last.error : null;
  if (error && error !== previousError) {
    setLast({ workflowPermanentId, error });
  }
  const failed = errorUpdatedAt > dataUpdatedAt;
  if (isPaymentRequiredError(error ?? (failed ? previousError : null))) {
    return { kind: "credits", retry };
  }
  if ((failed || isRateLimited) && !data?.browser_session_id) {
    return { kind: "error", retry };
  }
  return null;
}

export function BrowserStartFailureActions({
  failure,
}: {
  failure: BrowserStartFailure;
}) {
  return (
    <div className="mt-2 flex gap-2">
      {failure.kind === "credits" ? (
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() =>
            window.open("/billing", "_blank", "noopener,noreferrer")
          }
        >
          Go to Billing
        </Button>
      ) : null}
      <Button type="button" variant="outline" size="sm" onClick={failure.retry}>
        Retry
      </Button>
    </div>
  );
}
