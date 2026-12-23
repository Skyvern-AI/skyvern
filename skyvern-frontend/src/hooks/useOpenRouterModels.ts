import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";

import type { ModelOption } from "@/components/modelOptions";

const OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models";

type OpenRouterModel = {
  id: string;
  name?: string;
  architecture?: { input_modalities?: Array<string> };
  supported_parameters?: Array<string>;
};

function isAgentic(model: OpenRouterModel): boolean {
  return (
    (model.architecture?.input_modalities ?? []).includes("image") &&
    (model.supported_parameters ?? []).includes("tools")
  );
}

// OpenRouter's public catalog, which needs no key. An unreachable catalog is an empty list; the picker still takes
// a typed model id.
function useOpenRouterModels({
  enabled,
  agentic = false,
}: {
  enabled: boolean;
  agentic?: boolean;
}) {
  const { data, isLoading } = useQuery({
    queryKey: ["openRouterModels"],
    queryFn: async (): Promise<Array<OpenRouterModel>> => {
      const response = await fetch(OPENROUTER_MODELS_URL);
      if (!response.ok) {
        throw new Error(`OpenRouter answered ${response.status}`);
      }
      const body = (await response.json()) as { data?: Array<OpenRouterModel> };
      return body.data ?? [];
    },
    enabled,
    retry: 1,
    staleTime: 60 * 60_000,
  });
  const models = useMemo<Array<ModelOption>>(
    () =>
      enabled
        ? (data ?? [])
            .filter((model) => !agentic || isAgentic(model))
            .map((model) => ({
              value: model.id,
              label: model.name || model.id,
            }))
        : [],
    [data, enabled, agentic],
  );
  return { models, isLoading };
}

export { useOpenRouterModels };
