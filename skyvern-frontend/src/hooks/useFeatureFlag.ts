import { createContext, useContext } from "react";
import { WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG } from "@/util/featureFlags";

/**
 * Context for feature flag evaluation. Defaults to a no-op that always
 * returns undefined (OSS behavior). The cloud build provides the real
 * evaluator via FeatureFlagContext.Provider in cloud/Providers.tsx.
 */
export const FeatureFlagContext = createContext<
  (flagName: string) => boolean | undefined
>((flagName) =>
  flagName === WORKFLOW_INTEGRATION_UPDATES_ENABLED_FLAG ? false : undefined,
);

export function useFeatureFlag(flagName: string): boolean | undefined {
  const evaluate = useContext(FeatureFlagContext);
  return evaluate(flagName);
}
