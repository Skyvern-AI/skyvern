import { useQuery } from "@tanstack/react-query";
import { importWithRetry } from "@/util/lazyWithReload";

export function useGallery() {
  return useQuery({
    queryKey: ["employeeGallery"],
    queryFn: () => importWithRetry(() => import("./gallery")),
    staleTime: Infinity,
  });
}
