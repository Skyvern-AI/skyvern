import { useInfiniteQuery } from "@tanstack/react-query";
import { isAxiosError } from "axios";

import { getClient } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";

export type FilePage = {
  page: number;
  width: number;
  height: number;
  image: string;
  // Their places are in the image's pixels.
  words: Array<
    [text: string, left: number, top: number, right: number, bottom: number]
  >;
};

type FilePages = { page_count: number; pages: Array<FilePage> };

/** The pages of a stored PDF as pictures, drawn by the server a few at a time. */
export function useFilePages(path: string | null) {
  const credentialGetter = useCredentialGetter();
  return useInfiniteQuery({
    queryKey: ["filePages", path],
    initialPageParam: 1,
    queryFn: async ({ pageParam }) => {
      const client = await getClient(credentialGetter, "sans-api-v1");
      const response = await client.get<FilePages>(path ?? "", {
        params: { first_page: pageParam },
      });
      return response.data;
    },
    getNextPageParam: ({ page_count, pages }) => {
      const last = pages[pages.length - 1]?.page;
      return last && last < page_count ? last + 1 : undefined;
    },
    enabled: path !== null,
    // A file that is gone or is no PDF stays so, but a server that is busy (503)
    // or restarts (499) can answer a moment later.
    retry: (failures, error) =>
      failures < 3 &&
      !(isAxiosError(error) && error.response && error.response.status < 499),
    retryOnMount: false,
    refetchOnWindowFocus: false,
    staleTime: Infinity,
  });
}
