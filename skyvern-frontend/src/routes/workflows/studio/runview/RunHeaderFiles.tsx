import { DownloadIcon, FileIcon } from "@radix-ui/react-icons";

import { ArtifactDownloadLink } from "@/components/ArtifactDownloadLink";
import { Button } from "@/components/ui/button";

import { formatFileSize } from "../runProjections";
import { type RunOutputFile } from "./RunOutputsSection";

const VISIBLE_FILES = 3;

type RunHeaderFilesProps = {
  files: RunOutputFile[];
  onOpenFile: (url: string) => void;
};

export function RunHeaderFiles({ files, onOpenFile }: RunHeaderFilesProps) {
  if (files.length === 0) {
    return null;
  }
  const visible = files.slice(0, VISIBLE_FILES);
  const firstHidden = files[VISIBLE_FILES];

  return (
    <div>
      <ul className="divide-y divide-border/50">
        {visible.map((file) => (
          <li key={file.url} className="flex items-center gap-2.5 py-2 text-sm">
            <FileIcon className="size-4 shrink-0 text-muted-foreground" />
            <div className="min-w-0 flex-1">
              <button
                type="button"
                title={file.filename}
                className="block max-w-full truncate text-left text-foreground hover:underline"
                onClick={() => onOpenFile(file.url)}
              >
                {file.filename}
              </button>
              {typeof file.size === "number" ? (
                <div className="text-xs tabular-nums text-muted-foreground">
                  {formatFileSize(file.size)}
                </div>
              ) : null}
            </div>
            <Button asChild size="sm" className="shrink-0">
              <ArtifactDownloadLink
                href={file.url}
                refreshHref={file.refreshHref}
                aria-label={`Download ${file.filename}`}
              >
                <DownloadIcon className="mr-1.5 size-3.5" aria-hidden="true" />
                Download
              </ArtifactDownloadLink>
            </Button>
          </li>
        ))}
        {firstHidden ? (
          <li className="py-1.5">
            <button
              type="button"
              className="text-xs text-muted-foreground hover:text-foreground hover:underline"
              onClick={() => onOpenFile(firstHidden.url)}
            >
              +{files.length - VISIBLE_FILES} more
            </button>
          </li>
        ) : null}
      </ul>
    </div>
  );
}
