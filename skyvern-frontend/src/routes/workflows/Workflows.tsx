import { CreatorDirectoryBoundary } from "@/components/CreatorDirectoryBoundary";

import { WorkflowsFlat } from "./WorkflowsFlat";

function Workflows() {
  return (
    <CreatorDirectoryBoundary>
      <WorkflowsFlat />
    </CreatorDirectoryBoundary>
  );
}

export { Workflows };
