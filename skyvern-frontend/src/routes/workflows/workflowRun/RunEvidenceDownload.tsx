import { DownloadIcon } from "@radix-ui/react-icons";
import { useMutation } from "@tanstack/react-query";

import { getClient } from "@/api/AxiosClient";
import { Button } from "@/components/ui/button";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { downloadBlob } from "@/util/downloadBlob";
import { getErrorDetail } from "@/util/getErrorDetail";

// The shared client's interceptors read `detail` from a parsed body, so errors cannot stay binary.
function parseErrorBody(
  data: ArrayBuffer,
  _headers: unknown,
  status?: number,
): unknown {
  if (status === undefined || status < 400) {
    return data;
  }
  try {
    return JSON.parse(new TextDecoder().decode(data));
  } catch {
    return undefined;
  }
}

function savedMessage(omittedCount: number | null): string {
  if (omittedCount === null) {
    return "Saved. Check manifest.json for anything that was left out.";
  }
  if (omittedCount === 0) {
    return "Saved. Files you can't open are not included.";
  }
  return omittedCount === 1
    ? "Saved, but 1 item was left out. manifest.json says why."
    : `Saved, but ${omittedCount} items were left out. manifest.json says why.`;
}

export function RunEvidenceDownload({
  workflowRunId,
}: {
  workflowRunId: string;
}) {
  const credentialGetter = useCredentialGetter();
  const download = useMutation({
    mutationFn: async () => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.get<ArrayBuffer>(
        `/ember/runs/${workflowRunId}/evidence`,
        { responseType: "arraybuffer", transformResponse: parseErrorBody },
      );
      downloadBlob(
        [response.data],
        `${workflowRunId}-evidence.zip`,
        "application/zip",
      );
      const omittedCount: unknown =
        response.headers["x-evidence-omitted-count"];
      return typeof omittedCount === "string" ? Number(omittedCount) : null;
    },
  });

  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <Button
        size="sm"
        variant="secondary"
        className="max-md:h-10"
        disabled={download.isPending}
        onClick={() => download.mutate()}
      >
        <DownloadIcon className="mr-2 size-4" />
        {download.isPending ? "Preparing evidence…" : "Download evidence"}
      </Button>
      <span role="status" className="text-xs text-muted-foreground">
        {download.isSuccess ? savedMessage(download.data) : null}
        {download.isError
          ? `Nothing was saved. ${getErrorDetail(download.error) ?? "Try again."}`
          : null}
      </span>
    </div>
  );
}
