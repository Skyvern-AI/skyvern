import { cn } from "@/util/utils";
import { Outlet, useMatch, useSearchParams } from "react-router-dom";

// Mounted only under /agents (the /workflows alias redirects before this
// renders), so plain canonical-path matches suffice here.
function WorkflowsPageLayout() {
  const [searchParams] = useSearchParams();
  const embed = searchParams.get("embed");
  const workflowEditMatch = useMatch("/agents/:workflowPermanentId/edit");
  const workflowStudioMatch = useMatch("/agents/:workflowPermanentId/studio");
  const workflowBuildMatch = useMatch("/agents/:workflowPermanentId/build");
  const workflowBlockBuildMatch = useMatch(
    "/agents/:workflowPermanentId/:workflowRunId/:blockLabel/build",
  );
  const workflowDebugMatch = useMatch("/agents/:workflowPermanentId/debug");
  const agentsListMatch = useMatch("/agents");
  const agentRunsMatch = useMatch("/agents/:workflowPermanentId/runs");
  const workflowBlockDebugMatch = useMatch(
    "/agents/:workflowPermanentId/:workflowRunId/:blockLabel/debug",
  );
  const match =
    workflowEditMatch ||
    workflowStudioMatch ||
    workflowBuildMatch ||
    workflowBlockBuildMatch ||
    workflowDebugMatch ||
    workflowBlockDebugMatch ||
    embed === "true";
  return (
    <main
      className={cn({
        "container mx-auto": !match,
        // Room for the tables' row checkboxes, which hang in the left gutter; embedded pages need it too.
        // Phones get no gutter: the boxes are hover-revealed and the width is better spent on the table.
        "md:pl-12": agentsListMatch || agentRunsMatch,
      })}
    >
      <Outlet />
    </main>
  );
}

export { WorkflowsPageLayout };
