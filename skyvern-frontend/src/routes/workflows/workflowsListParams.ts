type WorkflowsListFilters = {
  search: string;
  folderId?: string | null;
  tags: string;
};

function buildWorkflowsListParams(
  page: number,
  pageSize: number,
  filters: WorkflowsListFilters,
): URLSearchParams {
  const params = new URLSearchParams();
  params.append("page", String(page));
  params.append("page_size", String(pageSize));
  params.append("only_workflows", "true");
  if (filters.search) {
    params.append("search_key", filters.search);
  }
  if (filters.folderId) {
    params.append("folder_id", filters.folderId);
  }
  if (filters.tags) {
    params.append("tags", filters.tags);
  }
  return params;
}

export { buildWorkflowsListParams };
export type { WorkflowsListFilters };
