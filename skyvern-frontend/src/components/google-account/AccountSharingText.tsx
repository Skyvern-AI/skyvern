import type { GoogleOAuthCredential } from "@/api/types";
import { cn } from "@/util/utils";
import {
  type Sharing,
  sharingWords,
  useSharingLabel,
} from "./useAccountSharing";

export function SharingLabel({
  sharing,
  organizationName,
  className,
}: {
  sharing: Sharing;
  organizationName: string;
  className?: string;
}) {
  const group = sharing === "organization";
  return (
    <span
      className={cn(
        "inline-flex min-w-0 items-center gap-1.5 whitespace-nowrap text-muted-foreground",
        className,
      )}
    >
      <svg
        aria-hidden="true"
        className="size-3.5 shrink-0"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
      >
        {group ? (
          <>
            <circle cx="6" cy="5" r="2.5" />
            <path d="M1 14a5 5 0 0 1 10 0M11 3.5a2.2 2.2 0 1 1 0 4.4M12 10a4 4 0 0 1 3 4" />
          </>
        ) : (
          <>
            <circle cx="8" cy="4.8" r="2.8" />
            <path d="M3 14a5 5 0 0 1 10 0" />
          </>
        )}
      </svg>
      <span className="truncate">
        {sharingWords(sharing, organizationName)}
      </span>
    </span>
  );
}

export function AccountSharingText({
  credential,
  className,
}: {
  credential: GoogleOAuthCredential;
  className?: string;
}) {
  const { visible, sharing, organizationName } = useSharingLabel(credential);
  return visible ? (
    <SharingLabel
      sharing={sharing}
      organizationName={organizationName}
      className={className}
    />
  ) : null;
}
