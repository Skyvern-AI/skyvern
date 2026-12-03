import {
  queryOptions,
  useInfiniteQuery,
  useQuery,
} from "@tanstack/react-query";
import { isAxiosError } from "axios";
import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import type { GoogleDriveFile } from "@/api/types";
import { driveItemRequest } from "@/util/googleDrivePicker";

type PagedGoogleDriveFiles = {
  files: GoogleDriveFile[];
  next_page_token: string | null;
  incomplete_search?: boolean;
};

export type GoogleDriveItem = {
  id: string;
  name: string;
  is_folder: boolean;
  web_view_link: string | null;
};

type Options = {
  credentialId: string;
  folders: boolean;
  query: string;
  enabled: boolean;
};

const PAGE_SIZE = 25;

export function useGoogleDriveFiles({
  credentialId,
  folders,
  query,
  enabled,
}: Options) {
  const credentialGetter = useCredentialGetter();

  return useInfiniteQuery<PagedGoogleDriveFiles>({
    queryKey: ["googleDrive", "files", credentialId, folders, query],
    queryFn: async ({ pageParam }) => {
      const client = await getClient(credentialGetter);
      const params = new URLSearchParams();
      params.append("credential_id", credentialId);
      params.append("folders", String(folders));
      params.append("page_size", String(PAGE_SIZE));
      if (query) params.append("q", query);
      if (pageParam) params.append("page_token", String(pageParam));
      const response = await client.get("/integrations/google/drive/files", {
        params,
      });
      return response.data as PagedGoogleDriveFiles;
    },
    getNextPageParam: (last) => last.next_page_token ?? undefined,
    initialPageParam: "",
    enabled: enabled && Boolean(credentialId),
  });
}

export function googleDriveItemQuery(
  credentialGetter: ReturnType<typeof useCredentialGetter>,
  credentialId: string | undefined,
  itemId: string | null,
) {
  return queryOptions<GoogleDriveItem>({
    queryKey: ["googleDrive", "item", credentialId, itemId],
    queryFn: async () => {
      const client = await getClient(credentialGetter);
      const request = driveItemRequest(itemId!);
      const response = await client.get(
        `/integrations/google/drive/files/${encodeURIComponent(request?.id ?? itemId!)}`,
        {
          params: { credential_id: credentialId },
          headers: request?.resourceKey
            ? { "X-Drive-Resource-Key": request.resourceKey }
            : undefined,
        },
      );
      return response.data as GoogleDriveItem;
    },
    enabled: Boolean(credentialId && itemId),
    // Other 4xx responses will not clear on retry; 408 and 429 can. A retrying lookup stays pending,
    // so list lookups keep their slot in the bounded loader while they back off.
    retry: (failureCount, error) =>
      !(
        isAxiosError(error) &&
        error.response !== undefined &&
        error.response.status < 500 &&
        error.response.status !== 408 &&
        error.response.status !== 429
      ) && failureCount < 3,
  });
}

export function useGoogleDriveItem(
  credentialId: string | undefined,
  itemId: string | null,
) {
  const credentialGetter = useCredentialGetter();
  return useQuery(googleDriveItemQuery(credentialGetter, credentialId, itemId));
}
