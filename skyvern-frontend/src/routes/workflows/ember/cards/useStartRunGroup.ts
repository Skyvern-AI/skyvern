import { useMutation } from "@tanstack/react-query";

import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";

import { useNextStepStore } from "../nextStepStore";
import type { RunGroupItem } from "./nextStepAccounts";
import type { Group } from "./runGroup";

export function useStartRunGroup(workflowPermanentId: string) {
  const credentialGetter = useCredentialGetter();
  return useMutation({
    mutationFn: async ({
      items,
      columns,
    }: {
      items: RunGroupItem[];
      columns?: string[];
    }) => {
      // Retries share a key until this card remembers the resulting group.
      const store = useNextStepStore.getState();
      const entry = store.shown[workflowPermanentId];
      const input = JSON.stringify([workflowPermanentId, entry, items]);
      const digest = await crypto.subtle.digest(
        "SHA-256",
        new TextEncoder().encode(input),
      );
      const submissionKey = Array.from(new Uint8Array(digest), (byte) =>
        byte.toString(16).padStart(2, "0"),
      ).join("");
      const client = await getClient(credentialGetter);
      const { data } = await client.post<Group>("/workflow_run_groups", {
        workflow_id: workflowPermanentId,
        submission_key: submissionKey,
        max_concurrency: 1,
        items,
      });
      if (entry) {
        store.remember(workflowPermanentId, {
          ...entry,
          groupId: data.workflow_run_group_id,
          columns,
        });
      }
    },
  });
}
