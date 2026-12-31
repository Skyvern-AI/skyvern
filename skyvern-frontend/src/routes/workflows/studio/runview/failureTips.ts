import {
  ProxyLocation,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";

import type { CodeBlockFailure } from "../../workflowRun/codeBlockFailure";

type FailedRun = Pick<
  WorkflowRunStatusApiResponseWithWorkflow,
  "failure_reason" | "proxy_location" | "browser_session_id"
>;
export type RunNetwork = Omit<FailedRun, "failure_reason">;

// NONE can still go through the provider, so a refused run with NONE gets the tip too.
const onDefaultNetwork = ({ proxy_location, browser_session_id }: RunNetwork) =>
  !browser_session_id &&
  (!proxy_location ||
    proxy_location === ProxyLocation.None ||
    proxy_location === ProxyLocation.Residential);

const FAILURE_TIPS: Array<{
  match: (reason: string, run: FailedRun) => boolean;
  tip: string;
}> = [
  {
    match: (reason) => reason.includes("Invalid master password"),
    tip: "Tip: If inputting the master password via Docker Compose or in any container environment, make sure to double any dollar signs and do not surround it with quotes.",
  },
  {
    match: (reason, run) =>
      reason.includes("The proxy provider refused this domain.") &&
      onDefaultNetwork(run),
    tip: "Our proxy provider refuses this website. Set Proxy Location to United States (ISP) and run it again.",
  },
];

export function matchFailureTips(run: FailedRun): string[] {
  const reason = run.failure_reason;
  if (!reason) {
    return [];
  }
  return FAILURE_TIPS.filter(({ match }) => match(reason, run)).map(
    ({ tip }) => tip,
  );
}

// A failed tunnel has other causes than a refusal too, so this says "may".
export const TUNNEL_ADVICE =
  "Our proxy provider may refuse this website. Set Proxy Location to United States (ISP) and run it again.";

/** What helps against a failed code step. */
export function codeFailureAdvice(
  { guidance, tunnelFailed }: CodeBlockFailure,
  network: RunNetwork | null,
): string {
  return tunnelFailed && network && onDefaultNetwork(network)
    ? TUNNEL_ADVICE
    : guidance;
}
