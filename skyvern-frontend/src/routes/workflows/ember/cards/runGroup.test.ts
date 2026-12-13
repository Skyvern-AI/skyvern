import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it } from "vitest";
import { chatShowsRunGroup } from "./runGroup";

describe("chatShowsRunGroup", () => {
  const unsubscribes: Array<() => void> = [];
  afterEach(() =>
    unsubscribes.splice(0).forEach((unsubscribe) => unsubscribe()),
  );

  function groupQuery(client: QueryClient, status: string, shown: boolean) {
    const queryKey = ["workflowRunGroup", `wrg_${status}`];
    client.setQueryData(queryKey, {
      workflow_run_group_id: `wrg_${status}`,
      status,
      items: [],
    });
    if (shown) {
      const observer = new QueryObserver(client, { queryKey, enabled: false });
      unsubscribes.push(observer.subscribe(() => undefined));
    }
  }

  it("keeps a chat rereading for a shown group however long ago it finished", () => {
    const client = new QueryClient();
    groupQuery(client, "finished", true);

    expect(chatShowsRunGroup(client)).toBe(true);
  });

  it("does not reread for a group no card in the chat shows", () => {
    const client = new QueryClient();
    groupQuery(client, "active", false);

    expect(chatShowsRunGroup(client)).toBe(false);
  });
});
