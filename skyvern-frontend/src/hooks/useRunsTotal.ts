import { buildRunsListParams, RunsListFilters } from "@/hooks/runsListParams";
import { useListTotal } from "@/hooks/useListTotal";

type Props = RunsListFilters & { enabled?: boolean };

function useRunsTotal({ enabled, ...filters }: Props) {
  return useListTotal({
    queryKeyPrefix: "runs",
    path: "/runs",
    apiVersion: "sans-api-v1",
    params: buildRunsListParams(1, 1, filters),
    enabled,
  });
}

export { useRunsTotal };
