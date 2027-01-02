import { ExternalLinkIcon } from "@radix-ui/react-icons";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { getClient } from "@/api/AxiosClient";
import type { ArtifactApiResponse } from "@/api/types";
import { Skeleton } from "@/components/ui/skeleton";
import { useArtifactImageSrc } from "@/hooks/useArtifactImageSrc";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { apiPathPrefix } from "@/util/env";
import { safeHttpUrl } from "@/util/httpUrl";
import { cn } from "@/util/utils";

import { isTaskVariantBlock } from "../../types/workflowTypes";
import { isBlockScreenshot } from "../../workflowRun/blockScreenshot";
import { isMaskedValue } from "../../workflowRun/secretMarkers";
import type { BlockInPane } from "./BlockResultViews";
import { maskAddress } from "./blockCardPrompt";
import { hostOf } from "./blockResult";
import { StepFailure } from "./StepFailure";
import { openedTitle, pageAddress } from "./stepAnswers";

export function Address({
  address,
  hostOnly = false,
  bar = false,
}: {
  address: string | null;
  hostOnly?: boolean;
  bar?: boolean;
}) {
  if (!address) return null;
  const shown = hostOnly
    ? hostOf(address)
    : maskAddress(address, { pathTokens: true });
  if (!shown) return null;
  const className = cn(
    "flex items-center gap-2",
    bar
      ? "border-b border-border bg-slate-elevation2 px-3 py-2 text-sm text-muted-foreground max-md:py-3"
      : "w-fit max-w-full text-lg",
  );
  const text = (
    <span className={bar ? "flex-1 truncate" : "min-w-0 break-words"}>
      {shown}
    </span>
  );
  // A link would open, and show on hover, what the text leaves out.
  if (shown !== address || isMaskedValue(address)) {
    return (
      <div title={shown} className={className}>
        {text}
      </div>
    );
  }
  return (
    <a
      href={safeHttpUrl(address) ?? undefined}
      target="_blank"
      rel="noreferrer"
      title={shown}
      className={cn(
        className,
        "hover:underline",
        bar &&
          "hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
      )}
    >
      {text}
      <ExternalLinkIcon className="size-4 shrink-0" />
    </a>
  );
}

// Each block starts with a picture of the page left by its predecessor.
function pictureSources(
  { next, block, firstBrowserStep }: BlockInPane,
  address: string | null,
) {
  const ids: string[] = [];
  for (const step of next.slice(0, 3)) {
    if (step.block_type === "goto_url") break;
    if (
      isTaskVariantBlock(step) &&
      step.url &&
      address &&
      safeHttpUrl(step.url) &&
      safeHttpUrl(step.url) !== safeHttpUrl(address)
    )
      break;
    ids.push(step.workflow_run_block_id);
  }
  if (firstBrowserStep) ids.push(block.workflow_run_block_id);
  return ids;
}

// Mount the next lookup only if this block has no usable capture.
function PagePicture({
  ids,
  title,
  address,
  running,
}: {
  ids: string[];
  title: string;
  address: string | null;
  running: boolean;
}) {
  const [id, ...rest] = ids;
  const credentialGetter = useCredentialGetter();
  const { data: shot, isLoading } = useQuery({
    queryKey: ["workflowRunBlock", id, "artifacts"],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      return (
        await client.get<ArtifactApiResponse[]>(
          `${apiPathPrefix}/workflow_run_block/${id}/artifacts`,
        )
      ).data;
    },
    enabled: Boolean(id),
    // The API sends the newest artifacts first.
    select: (artifacts) => artifacts.filter(isBlockScreenshot).pop(),
    refetchInterval: running ? 5000 : false,
    refetchOnWindowFocus: false,
    staleTime: running ? 0 : Infinity,
    retry: 1,
  });
  const { src, onImageError, imageFailed } = useArtifactImageSrc(shot);
  const [loaded, setLoaded] = useState<string>();
  if (!isLoading && (!src || imageFailed)) {
    return rest.length ? (
      <PagePicture
        ids={rest}
        title={title}
        address={address}
        running={running}
      />
    ) : (
      <Address address={address} />
    );
  }
  const ready = src && loaded === src;
  return (
    <div className="w-full shrink-0 overflow-hidden rounded-lg border border-border">
      <Address address={address} bar />
      {!ready ? (
        <Skeleton className="aspect-video w-full rounded-none" />
      ) : null}
      {src ? (
        <img
          className={cn("h-auto w-full", !ready && "hidden")}
          alt={title}
          src={src}
          onLoad={() => setLoaded(src)}
          onError={onImageError}
        />
      ) : null}
    </div>
  );
}

export function OpenedPage({ result }: { result: BlockInPane }) {
  const { block, definition, hidesAddress, view } = result;
  const address = pageAddress(block, definition);
  const title = openedTitle(address);
  return (
    <div className="flex size-full min-w-0 flex-col gap-7 overflow-auto p-6 text-foreground">
      {view?.failed ? (
        <>
          <StepFailure
            status={block.status}
            reason={view.sentence}
            detail={view.detail}
          />
          <Address address={address} hostOnly={hidesAddress} />
        </>
      ) : (
        <>
          <h2 className="break-words text-xl font-semibold">{title}</h2>
          <PagePicture
            ids={pictureSources(result, address)}
            title={title}
            // The title names the website already.
            address={hidesAddress ? null : address}
            running={!result.runOver}
          />
        </>
      )}
    </div>
  );
}
