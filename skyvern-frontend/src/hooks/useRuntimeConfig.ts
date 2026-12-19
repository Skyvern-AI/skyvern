import { getClient } from "@/api/AxiosClient";
import { useQuery } from "@tanstack/react-query";

export type RuntimeConfigResponse = {
  environment?: string;
  code_block_access?: boolean;
  workflow_integration_updates_enabled?: boolean;
  warnings?: string[];
};

function useRuntimeConfig() {
  return useQuery<RuntimeConfigResponse>({
    queryKey: ["runtimeConfig"],
    queryFn: async () => {
      const client = await getClient(null, "sans-api-v1");
      return client.get("/config/runtime").then((response) => response.data);
    },
    staleTime: 5 * 60 * 1000,
    gcTime: 30 * 60 * 1000,
    refetchOnWindowFocus: false,
    retry: 1,
  });
}

export { useRuntimeConfig };
