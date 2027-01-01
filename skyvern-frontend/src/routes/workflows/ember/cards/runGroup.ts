import { useQuery, type QueryClient } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { getClient } from "@/api/AxiosClient";
import type { Status } from "@/api/types";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { statusIsNotFinalized } from "@/routes/tasks/types";
import {
  getActiveOrgQueryKeyScope,
  getOrgScopedQueryKey,
  useActiveOrgId,
} from "@/store/ActiveOrgContext";
import type { AccountGroupOutcome } from "../emberTypes";

const POLL_MS = 5000;

type GroupStatus = "active" | "cancel_requested" | "paused" | "finished";

interface GroupItem {
  key: string;
  position: number;
  workflow_run_id: string;
  run_status: Status | null;
  outcome: AccountGroupOutcome;
}

interface Group {
  workflow_run_group_id: string;
  status: GroupStatus;
  items: GroupItem[];
}

const OUTCOME_LABEL: Record<AccountGroupOutcome, string> = {
  pending: "Waiting",
  in_progress: "Running",
  completed: "Completed",
  failed: "Failed before acting",
  unknown: "Unknown, may have acted",
  canceled: "Canceled",
};

const OUTCOME_ORDER: AccountGroupOutcome[] = [
  "pending",
  "in_progress",
  "completed",
  "failed",
  "unknown",
  "canceled",
];

const UNFINISHED_OUTCOMES: ReadonlySet<AccountGroupOutcome> = new Set([
  "pending",
  "in_progress",
]);

// The server can call a started run "unknown" while that run still goes on.
function goesOn({ outcome, run_status }: GroupItem): boolean {
  return (
    UNFINISHED_OUTCOMES.has(outcome) ||
    (outcome === "unknown" &&
      run_status !== null &&
      statusIsNotFinalized({ status: run_status }))
  );
}

// The server can close a group while one of its runs still goes on.
function isOver({ status, items }: Group): boolean {
  return status === "finished" && !items.some(goesOn);
}

function plural(count: number, noun: string): string {
  return count === 1 ? `1 ${noun}` : `${count} ${noun}s`;
}

const OUTCOME_CLASS: Partial<Record<AccountGroupOutcome, string>> = {
  failed: "text-rose-700 dark:text-rose-300",
  unknown: "text-amber-700 dark:text-yellow-400",
};

const STATUS_LABEL: Record<GroupStatus, string> = {
  active: "running",
  cancel_requested: "stopping",
  paused: "held",
  finished: "finished",
};

function isClientError(error: unknown): boolean {
  const status = isAxiosError(error) ? error.response?.status : undefined;
  return status !== undefined && status >= 400 && status < 500;
}

function useGroup(groupId: string | null, scopeKey = "workflowRunGroup") {
  const credentialGetter = useCredentialGetter();
  const scope = getActiveOrgQueryKeyScope(useActiveOrgId());
  return useQuery<Group>({
    queryKey: getOrgScopedQueryKey([scopeKey, groupId], scope),
    enabled: groupId !== null,
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const response = await client.get<Group>(
        `/workflow_run_groups/${groupId}`,
      );
      return response.data;
    },
    retry: (failureCount, error) => !isClientError(error) && failureCount < 3,
    refetchInterval: ({ state: { data, error } }) =>
      (data && isOver(data)) || isClientError(error) ? false : POLL_MS,
  });
}

// Only a chat that started a run group can have a check-back, and its turn can open any time after, so a chat that
// shows a started group keeps rereading history whatever the group's status.
function chatShowsRunGroup(client: QueryClient): boolean {
  return client
    .getQueryCache()
    .findAll({ queryKey: ["workflowRunGroup"] })
    .some(
      (query) =>
        query.getObserversCount() > 0 && query.state.data !== undefined,
    );
}

export {
  chatShowsRunGroup,
  goesOn,
  isClientError,
  isOver,
  OUTCOME_CLASS,
  OUTCOME_LABEL,
  OUTCOME_ORDER,
  STATUS_LABEL,
  UNFINISHED_OUTCOMES,
  plural,
  useGroup,
};
export type { Group, GroupItem, GroupStatus };
