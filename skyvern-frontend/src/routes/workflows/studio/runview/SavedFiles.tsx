import { DownloadIcon, EyeOpenIcon, FileIcon } from "@radix-ui/react-icons";
import { useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";

import { artifactIdFromContentUrl, freshArtifactUrl } from "@/api/artifactUrls";
import { ArtifactDownloadLink } from "@/components/ArtifactDownloadLink";
import { ZoomableImage } from "@/components/ZoomableImage";
import { Button } from "@/components/ui/button";
import { buttonVariants } from "@/components/ui/button-variants";
import { Skeleton } from "@/components/ui/skeleton";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import { useVisibleOnce } from "@/hooks/useVisibleOnce";
import { fileKey, useRunViewStore } from "@/store/RunViewStore";
import { cn } from "@/util/utils";

import {
  isRunDownloadFallbackUrl,
  unexpiredRunDownloadUrl,
  urlKey,
} from "../../workflowRun/blockDownloadedFiles";
import { formatFileSize } from "../runProjections";
import {
  type BlockInPane,
  FilePages,
  Files,
  PagesColumn,
  SheetTable,
} from "./BlockResultViews";
import { pagesPath, type PagedFile, type ResultFile } from "./blockResult";
import { useFilePages } from "./useFilePages";
import { MAX_SHEET_BYTES, useSavedSheet } from "./useSavedSheet";
import { StepFailure } from "./StepFailure";

type FileProps = {
  file: ResultFile;
  blockId: string;
  multiple: boolean;
};

function FileCard({
  file: { name, size, href },
  blockId,
  children,
}: FileProps & { children?: ReactNode }) {
  const credentialGetter = useCredentialGetter();
  return (
    <div className="m-auto flex w-full max-w-[380px] shrink-0 flex-col items-center rounded-lg bg-slate-elevation2 p-8 text-center">
      <FileIcon className="mb-4 size-12 text-muted-foreground" />
      <h2
        title={name}
        className="line-clamp-2 max-w-full break-words text-lg font-semibold"
      >
        {name}
      </h2>
      {size !== null && (
        <span className="mt-1 text-sm tabular-nums text-muted-foreground">
          {formatFileSize(size)}
        </span>
      )}
      {children}
      {href && (
        <ArtifactDownloadLink
          href={href}
          refreshHref={
            isRunDownloadFallbackUrl(href)
              ? async () =>
                  unexpiredRunDownloadUrl(
                    await freshArtifactUrl(credentialGetter, href, blockId),
                  )
              : undefined
          }
          target={artifactIdFromContentUrl(href) ? undefined : "_blank"}
          rel="noreferrer"
          aria-label={`Download ${name}`}
          className={buttonVariants({
            variant: "secondary",
            className: cn(
              "w-full gap-2",
              children ? "mt-2 max-md:h-11" : "mt-6",
            ),
          })}
        >
          <DownloadIcon className="size-4" /> Download
        </ArtifactDownloadLink>
      )}
    </div>
  );
}

function FileFrame({
  children,
  ...props
}: FileProps & { children?: ReactNode }) {
  if (!children && !props.multiple) return <FileCard {...props} />;
  return (
    <>
      <div className="sticky top-0 z-10 shrink-0 bg-slate-elevation1 font-medium [&>ul>li]:py-0">
        <Files large files={[props.file]} blockId={props.blockId} />
      </div>
      {children}
    </>
  );
}

function ClosedFile({ onOpen, ...props }: FileProps & { onOpen: () => void }) {
  const button = (
    <Button
      variant="secondary"
      size={props.multiple ? "sm" : "default"}
      aria-label={`Show ${props.file.name}`}
      onClick={onOpen}
      className={cn(
        "gap-2 max-md:h-11",
        props.multiple ? "self-start" : "mt-6 w-full",
      )}
    >
      <EyeOpenIcon className="size-4" /> Show file
    </Button>
  );
  return props.multiple ? (
    <FileFrame {...props}>{button}</FileFrame>
  ) : (
    <FileCard {...props}>{button}</FileCard>
  );
}

function LoadingFile() {
  return <Skeleton className="h-48 w-full flex-1" />;
}

function SheetFile({ href, ...props }: FileProps & { href: string }) {
  const { ref, visible } = useVisibleOnce<HTMLDivElement>("0px");
  const { data, isPending } = useSavedSheet(
    href,
    props.blockId,
    /\.tsv$/i.test(props.file.name),
    visible,
  );
  if (!isPending && !data) return <FileFrame {...props} />;
  return (
    <FileFrame {...props}>
      <div
        ref={ref}
        className={cn(
          "min-h-0 overflow-auto",
          props.multiple ? "max-h-[60cqh]" : "flex-1",
        )}
      >
        {data ? <SheetTable sheet={data} small={false} /> : <LoadingFile />}
      </div>
    </FileFrame>
  );
}

function PictureFile({ href, ...props }: FileProps & { href: string }) {
  const credentialGetter = useCredentialGetter();
  const [loaded, setLoaded] = useState(false);
  const [failed, setFailed] = useState(false);
  const { ref, visible } = useVisibleOnce<HTMLDivElement>("0px");
  const { data: src, isError } = useQuery({
    queryKey: ["savedPicture", props.blockId, urlKey(href)],
    queryFn: () => freshArtifactUrl(credentialGetter, href, props.blockId),
    enabled: visible,
    refetchOnWindowFocus: false,
    gcTime: 0,
  });
  if (failed || isError) return <FileFrame {...props} />;
  return (
    <FileFrame {...props}>
      <div
        ref={ref}
        className={cn(!props.multiple && "min-h-0 flex-1 overflow-auto")}
      >
        {!loaded && <LoadingFile />}
        {src && (
          <ZoomableImage
            src={src}
            alt={props.file.name}
            className={cn(
              "mx-auto h-auto max-w-full border border-border",
              !loaded && "hidden",
            )}
            onLoad={() => setLoaded(true)}
            onError={() => setFailed(true)}
          />
        )}
      </div>
    </FileFrame>
  );
}

function SinglePdf({ page, ...props }: FileProps & { page: PagedFile }) {
  const { data, isPending } = useFilePages(page.path);
  return (
    <FileFrame {...props}>
      {isPending ? (
        <LoadingFile />
      ) : data?.pages[0]?.pages.length ? (
        <PagesColumn files={[page]} />
      ) : null}
    </FileFrame>
  );
}

// In a stack the outer pane scrolls through all the pages of each PDF.
function StackedPdf({ page, ...props }: FileProps & { page: PagedFile }) {
  const { ref, visible } = useVisibleOnce<HTMLDivElement>("0px");
  const { data, isPending } = useFilePages(visible ? page.path : null);
  if (!isPending && !data?.pages[0]?.pages.length)
    return <FileFrame {...props} />;
  return (
    <FileFrame {...props}>
      <div ref={ref}>
        {isPending ? <LoadingFile /> : <FilePages file={page} named={false} />}
      </div>
    </FileFrame>
  );
}

function contentOfFile(result: BlockInPane, props: FileProps) {
  const {
    file: { name, href, size },
    multiple,
  } = props;
  if (!href) return null;
  if (
    /\.(csv|tsv)$/i.test(name) &&
    (size === null || size <= MAX_SHEET_BYTES)
  ) {
    return <SheetFile {...props} href={href} />;
  }
  if (/\.(png|jpe?g|gif|webp)$/i.test(name)) {
    return <PictureFile {...props} href={href} />;
  }
  if (!/\.pdf$/i.test(name)) return null;
  const path = pagesPath(href, result.block.workflow_run_id);
  const page = result.view?.pages.find((item) => item.path === path);
  if (!page) return null;
  return multiple ? (
    <StackedPdf {...props} page={page} />
  ) : (
    <SinglePdf {...props} page={page} />
  );
}

function SavedFile({
  result,
  index,
  ...props
}: FileProps & { result: BlockInPane; index: number }) {
  const key = fileKey(props.blockId, index);
  const opened = useRunViewStore((s) => s.openedFiles.includes(key));
  const openFile = useRunViewStore((s) => s.openFile);
  const content = contentOfFile(result, props);
  if (!content) return <FileFrame {...props} />;
  if (result.hidesFiles && !opened) {
    return <ClosedFile {...props} onOpen={() => openFile(key)} />;
  }
  return content;
}

/** A PDF that the step only read. Once it is open, the pane draws it as in every other run. */
function ClosedPdf({
  name,
  blockId,
}: {
  name: string | null;
  blockId: string;
}) {
  const openFile = useRunViewStore((s) => s.openFile);
  return (
    <ClosedFile
      file={{ name: name ?? "File", size: null, note: null, href: null }}
      blockId={blockId}
      multiple={false}
      onOpen={() => openFile(fileKey(blockId, 0))}
    />
  );
}

export function SavedFiles({ result }: { result: BlockInPane }) {
  const { block, view } = result;
  if (!view) return null;
  const files = view.made.flatMap((part) =>
    part.kind === "files" ? part.files : [],
  );
  const multiple = files.length > 1;
  const pdf = files.length === 0 ? view.pages[0] : undefined;
  return (
    <div className="flex size-full min-w-0 flex-col gap-5 overflow-auto p-6 text-foreground">
      {view.failed ? (
        <StepFailure
          status={block.status}
          reason={view.sentence}
          detail={view.detail}
        />
      ) : !files.length && !pdf ? (
        <p className="m-auto text-sm text-muted-foreground">{view.sentence}</p>
      ) : null}
      {pdf && (
        <ClosedPdf name={pdf.name} blockId={block.workflow_run_block_id} />
      )}
      {files.length > 0 && (
        <div
          className={cn(
            "min-h-0 flex-1",
            multiple
              ? "space-y-7 overflow-auto [container-type:size]"
              : "flex flex-col",
          )}
        >
          {files.map((file, index) => (
            <section
              // Each read of the run signs its links again, and an opened file must stay open.
              key={`${index}:${urlKey(file.href ?? "")}`}
              className={cn(
                "flex flex-col gap-3",
                !multiple && "min-h-0 flex-1",
              )}
            >
              <SavedFile
                result={result}
                index={index}
                blockId={block.workflow_run_block_id}
                file={file}
                multiple={multiple}
              />
            </section>
          ))}
        </div>
      )}
    </div>
  );
}
