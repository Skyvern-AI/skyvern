import { useMemo } from "react";

import { useHasCapability } from "@/store/PageSlots";

import type { EmberMessageFeedback } from "./emberTypes";
import type { TurnNarrativeState } from "./narrativeState";
import { workedTurn, type WorkedTurn } from "./nextStep";
import { useNextStepStore } from "./nextStepStore";

export function useNextStepTurn({
  messages,
  acceptedTurnIds,
  chatId,
  workflowPermanentId,
}: Readonly<{
  messages: ReadonlyArray<{
    narrative?: TurnNarrativeState | null;
    feedback?: EmberMessageFeedback | null;
  }>;
  acceptedTurnIds: ReadonlySet<string>;
  chatId: string | null;
  workflowPermanentId: string | undefined;
}>): WorkedTurn | null {
  const canEdit = useHasCapability("workflow.update");
  const remembered = useNextStepStore((state) =>
    workflowPermanentId ? state.shown[workflowPermanentId] : undefined,
  );
  const confirmedRuns = useNextStepStore((state) => state.confirmedRuns);
  const eligible =
    canEdit &&
    !!workflowPermanentId &&
    !!chatId &&
    (!remembered || remembered.chatId === chatId);
  return useMemo(
    () =>
      eligible
        ? workedTurn(
            messages,
            acceptedTurnIds,
            confirmedRuns,
            remembered?.turnId ?? null,
          )
        : null,
    [eligible, messages, acceptedTurnIds, confirmedRuns, remembered?.turnId],
  );
}
