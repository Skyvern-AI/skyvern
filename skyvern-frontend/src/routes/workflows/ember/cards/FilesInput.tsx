import { Cross2Icon, PlusIcon, ReloadIcon } from "@radix-ui/react-icons";
import { useIsMutating, useMutation } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { isBrowserFetchableUrl } from "@/components/fileUploadLink";
import { Button } from "@/components/ui/button";
import { FILE_SIZE_LIMIT_IN_BYTES, useUploadFile } from "@/hooks/useUploadFile";
import { getErrorDetail } from "@/util/getErrorDetail";

import {
  fileNameOf,
  onSamplePage,
  type FilesKind,
} from "../../templateGuidance";

// Not .heic, the format of an iPhone: the phone then hands over a .jpg, which an agent can read.
const PHOTO_TYPES =
  "image/jpeg,image/png,image/gif,image/bmp,image/webp,image/tiff,image/avif";

type Props = {
  kind: FilesKind;
  addresses: string[];
  // Gets the list as it is by then: an upload may end after another change.
  onChange: (change: (addresses: string[]) => string[]) => void;
  mutationKey: string[];
  labelledBy: string;
  describedBy?: string;
};

function FilesInput({
  kind,
  addresses,
  onChange,
  mutationKey,
  labelledBy,
  describedBy,
}: Props) {
  const uploadFile = useUploadFile();
  const picker = useRef<HTMLInputElement>(null);
  // One after the other: the list keeps the order in which they were chosen. With a mutation's own `scope`
  // the rest would wait as long as somebody looks at another tab.
  const lastUpload = useRef<Promise<unknown>>(Promise.resolve());
  const [failures, setFailures] = useState<string[]>([]);
  const adding = useIsMutating({ mutationKey });
  const upload = useMutation({
    mutationKey,
    mutationFn: (file: File) => {
      if (file.size > FILE_SIZE_LIMIT_IN_BYTES) {
        throw new Error("It's larger than 30 MB.");
      }
      const uploaded = lastUpload.current.then(() => uploadFile(file));
      lastUpload.current = uploaded.catch(() => undefined);
      return uploaded;
    },
    // Our examples go with the first file of somebody's own: a run would take both.
    onSuccess: ({ s3uri }) =>
      onChange((all) => [
        ...all.filter((address) => !onSamplePage([address])),
        s3uri,
      ]),
    onError: (error, { name }) =>
      setFailures((all) => [
        ...all,
        `Couldn't add ${name}. ${getErrorDetail(error) ?? ""}`,
      ]),
  });

  return (
    <div role="group" aria-labelledby={labelledBy} className="space-y-2">
      {addresses.length > 0 ? (
        <ul className="max-h-52 divide-y overflow-y-auto rounded-md border text-sm max-md:max-h-56">
          {addresses.map((address, index) => {
            const name = fileNameOf(address);
            return (
              <li
                key={index}
                className="flex items-center justify-between gap-2 pl-3 pr-1"
              >
                {isBrowserFetchableUrl(address) ? (
                  <a
                    href={address}
                    target="_blank"
                    rel="noreferrer"
                    title={name}
                    className="truncate py-2 hover:underline"
                  >
                    {name}
                  </a>
                ) : (
                  <span title={name} className="truncate py-2">
                    {name}
                  </span>
                )}
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="size-8 shrink-0 text-muted-foreground max-md:size-10"
                  aria-label={`Remove ${name}`}
                  onClick={() =>
                    onChange((all) => all.filter((_, other) => other !== index))
                  }
                >
                  <Cross2Icon aria-hidden="true" />
                </Button>
              </li>
            );
          })}
        </ul>
      ) : null}
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="max-md:h-11"
        aria-describedby={describedBy}
        onClick={() => picker.current?.click()}
      >
        {adding > 0 ? (
          <ReloadIcon className="mr-2 size-3.5 animate-spin" />
        ) : (
          <PlusIcon className="mr-2 size-3.5" />
        )}
        {adding > 0
          ? `Adding ${adding} ${adding === 1 ? kind.slice(0, -1) : kind}`
          : `Add ${kind}`}
      </Button>
      <input
        ref={picker}
        type="file"
        hidden
        multiple
        accept={kind === "photos" ? PHOTO_TYPES : undefined}
        onChange={(event) => {
          setFailures([]);
          for (const file of event.target.files ?? []) upload.mutate(file);
          // The same file can be chosen again.
          event.target.value = "";
        }}
      />
      {failures.length > 0 ? (
        <div role="alert" className="text-[11px] text-destructive">
          {failures.map((failure, index) => (
            <div key={index} className="break-words">
              {failure}
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

export { FilesInput };
