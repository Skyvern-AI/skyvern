import {
  ProxyLocation,
  type WorkflowRunStatusApiResponseWithWorkflow,
} from "@/api/types";

type FailedRun = Pick<
  WorkflowRunStatusApiResponseWithWorkflow,
  "failure_reason" | "proxy_location" | "browser_session_id"
>;

const FAILURE_TIPS: Array<{
  match: (reason: string, run: FailedRun) => boolean;
  tip: string;
}> = [
  {
    match: (reason) => reason.includes("Invalid master password"),
    tip: "Tip: If inputting the master password via Docker Compose or in any container environment, make sure to double any dollar signs and do not surround it with quotes.",
  },
  {
    // NONE can still go through the provider, so a refused run with NONE gets the tip too.
    match: (reason, { proxy_location, browser_session_id }) =>
      reason.includes("The proxy provider refused this domain.") &&
      !browser_session_id &&
      (!proxy_location ||
        proxy_location === ProxyLocation.None ||
        proxy_location === ProxyLocation.Residential),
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
