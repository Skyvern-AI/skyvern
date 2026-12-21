import { useRef } from "react";
import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { isAxiosError } from "axios";

import { getClientWithRequestHeaders } from "@/api/AxiosClient";
import type {
  UpdateWebhookHeadersRequest,
  WebhookHeadersResponse,
} from "@/api/types";
import { useToast } from "@/components/ui/use-toast";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";

const queryKey = ["webhookHeaders"] as const;
const path = "/webhooks/headers";

export type SavedConfig = {
  origins: string[];
  names: string[];
  isUnreadable: boolean;
};

class StaleDraft extends Error {}

function sameList(left: string[], right: string[]) {
  return (
    left.length === right.length && left.every((item, i) => item === right[i])
  );
}

export function matchesBase(
  base: SavedConfig,
  data: WebhookHeadersResponse | null | undefined,
) {
  return (
    base.isUnreadable === (data === null) &&
    sameList(base.origins, data?.origins ?? []) &&
    sameList(base.names, Object.keys(data?.headers ?? {}))
  );
}

export function useWebhookHeaders() {
  const credentialGetter = useCredentialGetter();
  const queryClient = useQueryClient();
  const { toast } = useToast();

  async function read(signal?: AbortSignal) {
    const { client, headers } = await getClientWithRequestHeaders(
      credentialGetter,
      "sans-api-v1",
    );
    const response = await client.get<WebhookHeadersResponse>(path, {
      headers,
      signal,
      validateStatus: (status) => status === 200 || status === 409,
    });
    // Cache a 409 as null so a failed refetch cannot restore older readable data.
    const data = response.status === 409 ? null : response.data;
    return { client, headers: response.config.headers, data };
  }

  const query = useQuery({
    queryKey,
    queryFn: async ({ signal }) => (await read(signal)).data,
    // Structural sharing can keep the old key order when all values are masked.
    structuralSharing: false,
  });
  const isUnreadable = query.data === null;
  const isSaving = useIsMutating({ mutationKey: queryKey }) > 0;

  // Switching organizations clears the mutation cache, even if a request is still in flight.
  function isCurrent(base: SavedConfig) {
    const pending = queryClient
      .getMutationCache()
      .find({ mutationKey: queryKey, status: "pending" });
    return pending?.state.variables === base;
  }

  async function cacheResponse(
    base: SavedConfig,
    data: WebhookHeadersResponse | null,
  ) {
    if (!isCurrent(base)) return false;
    await queryClient.cancelQueries({ queryKey });
    if (!isCurrent(base)) return false;
    queryClient.setQueryData(queryKey, data);
    return true;
  }

  // React Query retains mutation variables and errors. Keep the body out of both,
  // including the request config attached to an Axios error.
  const pendingBody = useRef<UpdateWebhookHeadersRequest | null>(null);
  const mutation = useMutation({
    mutationKey: queryKey,
    networkMode: "always",
    retry: false,
    mutationFn: async (base: SavedConfig) => {
      const body = pendingBody.current;
      pendingBody.current = null;
      const fallback = "Try again.";
      if (!body) throw new Error(fallback);
      const { client, headers, data } = await read().catch(() => {
        throw new Error(fallback);
      });
      if (!(await cacheResponse(base, data)) || !matchesBase(base, data)) {
        throw new StaleDraft();
      }
      try {
        // Retrying with fresh credentials could write to a different organization.
        const config = { headers, signedOutRetry: true, uiSessionRetry: true };
        // Axios drops keys like "constructor" when copying object bodies.
        const response = await client.put<WebhookHeadersResponse>(
          path,
          JSON.stringify(body),
          config,
        );
        return response.data;
      } catch (error) {
        const response = isAxiosError<{ detail?: unknown }>(error)
          ? error.response
          : undefined;
        if (response && response.status >= 400 && response.status < 500) {
          const detail = response.data?.detail;
          throw new Error(typeof detail === "string" ? detail : fallback);
        }
        if (isCurrent(base)) await queryClient.invalidateQueries({ queryKey });
        throw new Error(fallback);
      }
    },
    onSuccess: async (data, base) => {
      if (await cacheResponse(base, data)) {
        await queryClient.invalidateQueries({ queryKey });
      }
    },
    onError: (error: Error, base) => {
      if (error instanceof StaleDraft || !isCurrent(base)) return;
      toast({
        title: "Couldn't save webhook headers",
        description: error.message,
        variant: "destructive",
      });
    },
  });

  function save(
    body: UpdateWebhookHeadersRequest,
    base: SavedConfig,
    onSuccess: () => void,
  ) {
    if (
      queryClient.isMutating({ mutationKey: queryKey }) ||
      pendingBody.current
    ) {
      return;
    }
    pendingBody.current = body;
    mutation.mutate(base, {
      onSuccess: () => {
        onSuccess();
        toast({ title: "Webhook headers saved" });
      },
    });
  }

  return {
    data: isUnreadable ? undefined : query.data,
    isLoading: query.isPending,
    isUnreadable,
    isSaving,
    save,
  };
}
