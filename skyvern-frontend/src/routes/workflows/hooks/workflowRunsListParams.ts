import { Status } from "@/api/types";

type WorkflowRunsListFilters = {
  statusFilters?: Array<Status>;
  search?: string;
  createdAtStart?: string;
  createdAtEnd?: string;
  tags?: string;
  includeEmberRuns?: boolean;
  runIds?: Array<string>;
};

function buildWorkflowRunsListParams(
  page: number,
  pageSize: number | undefined,
  isGlobalWorkflow: boolean,
  filters: WorkflowRunsListFilters,
): URLSearchParams {
  const params = new URLSearchParams();
  params.append("page", String(page));
  if (pageSize) {
    params.append("page_size", String(pageSize));
  }
  if (isGlobalWorkflow) {
    params.append("template", "true");
  }
  filters.statusFilters?.forEach((status) => {
    params.append("status", status);
  });
  if (filters.search) {
    params.append("search_key", filters.search);
  }
  if (filters.createdAtStart) {
    params.append("created_at_start", filters.createdAtStart);
  }
  if (filters.createdAtEnd) {
    params.append("created_at_end", filters.createdAtEnd);
  }
  if (filters.tags) {
    params.append("tags", filters.tags);
  }
  if (filters.includeEmberRuns) {
    params.append("include_ember_runs", "true");
  }
  filters.runIds?.forEach((runId) => {
    params.append("workflow_run_ids", runId);
  });
  return params;
}

export { buildWorkflowRunsListParams };
export type { WorkflowRunsListFilters };
