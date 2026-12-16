import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import type { BrowserSession } from "@/routes/workflows/types/browserSessionTypes";
import { useQuery } from "@tanstack/react-query";

function useExternalBrowserSession(browserSessionId?: string | null) {
  const credentialGetter = useCredentialGetter();
  const query = useQuery<Pick<BrowserSession, "source">>({
    // Deliberately the same key BrowserSession.tsx uses for its session query,
    // so react-query dedupes the fetch on pages that already load the session.
    queryKey: ["browserSession", browserSessionId],
    queryFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      return client
        .get(`/browser_sessions/${browserSessionId}`)
        .then((response) => response.data);
    },
    enabled: Boolean(browserSessionId),
    staleTime: 5 * 60 * 1000,
    refetchOnWindowFocus: false,
    retry: 1,
  });

  return {
    // A registered external browser is never streamed; consumers show a fixed panel and open no socket.
    isExternal: query.data?.source === "external",
    // Until the session answers, a stream opened now may be one an external session refuses.
    isLookupPending: Boolean(browserSessionId) && query.isPending,
  };
}

export { useExternalBrowserSession };
