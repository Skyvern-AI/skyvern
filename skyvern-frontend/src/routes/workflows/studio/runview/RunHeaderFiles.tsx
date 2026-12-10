import { DownloadIcon, FileIcon } from "@radix-ui/react-icons";

import { ArtifactDownloadLink } from "@/components/ArtifactDownloadLink";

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
    <div className="flex flex-col gap-1.5">
      <span className="text-xs font-medium text-muted-foreground">
        Downloaded files
      </span>
      <ul className="divide-y divide-border/50">
        {visible.map((file) => (
          <li
            key={file.url}
            className="flex items-center gap-2.5 py-1.5 text-sm"
          >
            <FileIcon className="size-4 shrink-0 text-muted-foreground" />
            <button
              type="button"
              title={file.filename}
              className="min-w-0 flex-1 truncate text-left text-foreground hover:underline"
              onClick={() => onOpenFile(file.url)}
            >
              {file.filename}
            </button>
            {typeof file.fileSize === "number" ? (
              <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                {formatFileSize(file.fileSize)}
              </span>
            ) : null}
            <ArtifactDownloadLink
              href={file.url}
              refreshHref={file.refreshHref}
              aria-label={`Download ${file.filename}`}
              title={`Download ${file.filename}`}
              className="shrink-0 rounded p-1 text-muted-foreground transition-colors hover:bg-slate-elevation4 hover:text-foreground"
            >
              <DownloadIcon className="size-4" />
            </ArtifactDownloadLink>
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
