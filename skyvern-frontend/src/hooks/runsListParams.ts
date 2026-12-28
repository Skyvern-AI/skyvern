import { Status, TaskRunType } from "@/api/types";

type RunsListFilters = {
  statusFilters?: Array<Status>;
  runTypeFilters?: Array<TaskRunType>;
  search?: string;
  tags?: string;
  workflowPermanentIds?: Array<string>;
  failureCategory?: string;
  excludeEmberRuns?: boolean;
};

function buildRunsListParams(
  page: number,
  pageSize: number,
  filters: RunsListFilters,
): URLSearchParams {
  const params = new URLSearchParams();
  params.append("page", String(page));
  params.append("page_size", String(pageSize));
  filters.statusFilters?.forEach((status) => {
    params.append("status", status);
  });
  filters.runTypeFilters?.forEach((runType) => {
    params.append("run_type", runType);
  });
  filters.workflowPermanentIds?.forEach((workflowPermanentId) => {
    params.append("workflow_permanent_id", workflowPermanentId);
  });
  if (filters.search) {
    params.append("search_key", filters.search);
  }
  if (filters.tags) {
    params.append("tags", filters.tags);
  }
  if (filters.failureCategory) {
    params.append("failure_category", filters.failureCategory);
  }
  if (filters.excludeEmberRuns) {
    params.append("exclude_ember_runs", "true");
  }
  return params;
}

export { buildRunsListParams };
export type { RunsListFilters };
