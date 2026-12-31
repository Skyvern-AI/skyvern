import { useQuery } from "@tanstack/react-query";
import { artifactIdFromContentUrl, freshArtifactUrl } from "@/api/artifactUrls";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { urlKey } from "../../workflowRun/blockDownloadedFiles";
import { delimitedSheet } from "./delimitedSheet";

export const MAX_SHEET_BYTES = 5 * 1024 * 1024;

// A size in the block output or the response headers can be missing or stale.
async function readText(response: Response) {
  const reader = response.body?.getReader();
  if (!reader) return null;
  try {
    if (Number(response.headers.get("content-length")) > MAX_SHEET_BYTES)
      return null;
    const decoder = new TextDecoder("utf-8", { fatal: true });
    let size = 0;
    let text = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return text + decoder.decode();
      size += value.byteLength;
      if (size > MAX_SHEET_BYTES) return null;
      text += decoder.decode(value, { stream: true });
    }
  } finally {
    await reader.cancel();
  }
}

export function useSavedSheet(
  href: string,
  blockId: string,
  tsv: boolean,
  visible: boolean,
) {
  const credentialGetter = useCredentialGetter();
  const id = artifactIdFromContentUrl(href);
  return useQuery({
    queryKey: ["savedSheet", blockId, id ?? urlKey(href), tsv],
    enabled: visible,
    retry: false,
    queryFn: async ({ signal }) => {
      // An expired signature can surface as a network error across origins.
      let response = await fetch(href, { signal }).catch(() => null);
      if (!response?.ok && id && !signal.aborted) {
        const fresh = await freshArtifactUrl(credentialGetter, href, blockId);
        if (fresh !== href && !signal.aborted)
          response = await fetch(fresh, { signal });
      }
      if (!response?.ok) return null;
      const text = await readText(response);
      if (!text) return null;
      // Some artifact responses wrap the file text in a JSON string.
      if (
        response.headers.get("content-type")?.startsWith("application/json")
      ) {
        const value: unknown = JSON.parse(text);
        return typeof value === "string" ? delimitedSheet(value, tsv) : null;
      }
      return delimitedSheet(text, tsv);
    },
    // A load that failed may be tried again.
    staleTime: ({ state }) => (state.data === null ? 0 : Infinity),
  });
}
