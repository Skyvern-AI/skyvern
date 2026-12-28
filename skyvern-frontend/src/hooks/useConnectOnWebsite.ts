import { useCallback } from "react";
import { queryClient } from "@/api/QueryClient";
import { useToast } from "@/components/ui/use-toast";
import { inDesktopApp } from "@/routes/workflows/studio/panes";

const RETURN_WINDOW_MS = 10 * 60 * 1000;
let returning: AbortController | undefined;

// For a page that does more once the account is connected: the person finishes on this page of the website instead.
export type WebsitePage = { path: string; refresh: string[] };

// The desktop app can't open a sign-in popup, so there connecting happens on the website, in the person's browser.
// Returns false outside the app, where the caller opens its own popup.
export function useConnectOnWebsite() {
  const { toast } = useToast();
  return useCallback(
    (provider: "Google" | "Microsoft", page?: WebsitePage): boolean => {
      if (!inDesktopApp()) return false;
      window.open(
        new URL(page?.path ?? "/integrations", window.location.origin).href,
        "_blank",
      );
      toast({
        title: `Connect ${provider} on the website`,
        description:
          "Skyvern opened in your browser. Come back here when you're done.",
      });
      // The window can stay visible behind the browser, and then nothing else reloads the accounts on return.
      const stale = [
        provider === "Google"
          ? "googleOAuthCredentials"
          : "microsoftOAuthCredentials",
        ...(page ? page.refresh : []),
      ];
      returning?.abort();
      const current = (returning = new AbortController());
      window.setTimeout(() => current.abort(), RETURN_WINDOW_MS);
      window.addEventListener(
        "focus",
        () => {
          for (const key of stale)
            void queryClient.invalidateQueries({ queryKey: [key] });
        },
        { signal: current.signal },
      );
      return true;
    },
    [toast],
  );
}
