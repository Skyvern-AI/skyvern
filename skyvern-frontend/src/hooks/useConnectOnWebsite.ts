import { useCallback } from "react";
import { queryClient } from "@/api/QueryClient";
import { useToast } from "@/components/ui/use-toast";
import {
  INTEGRATION_ACCOUNTS_QUERY_KEY,
  OAUTH_CONNECTIONS_QUERY_KEY,
} from "@/hooks/useOAuthConnections";
import { useUser } from "@/hooks/useUser";
import { inDesktopApp } from "@/routes/workflows/studio/panes";
import { useActiveOrgId } from "@/store/ActiveOrgContext";

const RETURN_WINDOW_MS = 10 * 60 * 1000;
let returning: AbortController | undefined;
// Everything that shows an account: on the website the person can connect
// more than the one that they left for.
const reloadOnReturn = new Set<string>([
  "googleOAuthCredentials",
  "microsoftOAuthCredentials",
  ...INTEGRATION_ACCOUNTS_QUERY_KEY,
  ...OAUTH_CONNECTIONS_QUERY_KEY,
]);

// Where sign-in continues on the website and which extra queries to refresh
// when the person returns to the app.
export type WebsitePage = { path: string; refresh?: string[] };

// Google forbids sign-in inside an app's own window, so the desktop app
// opens the website in the person's browser.
// Returns false outside the app, where the caller starts its own sign-in.
export function useConnectOnWebsite() {
  const { toast } = useToast();
  const { get: getUser } = useUser();
  const activeOrgId = useActiveOrgId();
  return useCallback(
    (provider: "Google" | "Microsoft", page?: WebsitePage): boolean => {
      if (!inDesktopApp()) return false;
      const url = new URL(
        page?.path ?? "/integrations",
        window.location.origin,
      );
      // The browser can show another organization. A person's own id stands
      // for the personal account.
      const org = activeOrgId ?? getUser()?.id;
      if (org) url.searchParams.set("org", org);
      window.open(url.href, "_blank");
      toast({
        title: `Connect ${provider} on the website`,
        description:
          "Skyvern opened in your browser. Come back here when you're done.",
      });
      // The window can stay visible behind the browser, and then nothing else reloads the accounts on return.
      for (const key of page?.refresh ?? []) reloadOnReturn.add(key);
      returning?.abort();
      const current = (returning = new AbortController());
      window.setTimeout(() => current.abort(), RETURN_WINDOW_MS);
      window.addEventListener(
        "focus",
        () => {
          for (const key of reloadOnReturn)
            void queryClient.invalidateQueries({ queryKey: [key] });
        },
        { signal: current.signal },
      );
      return true;
    },
    [activeOrgId, getUser, toast],
  );
}
