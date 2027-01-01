import { memo, useLayoutEffect } from "react";

import { useStudioShellContext } from "../../studio/StudioShellContext";
import type { WorkedTurn } from "../nextStep";
import { useNextStepStore } from "../nextStepStore";
import { useNextStepCard } from "../useNextStepCard";
import { NextStepCard } from "./NextStepCard";

type Props = Readonly<{
  turn: WorkedTurn;
  workflowPermanentId: string;
  chatId: string;
  captureEvent: (event: string, properties: Record<string, unknown>) => void;
  onShown: (turnId: string | null) => void;
}>;

export const LiveNextStepCard = memo(function LiveNextStepCard(props: Props) {
  const remembered = useNextStepStore(
    (state) =>
      state.shown[props.workflowPermanentId]?.turnId === props.turn.turnId,
  );
  const onScreen = useStudioShellContext().isPaneOnScreen?.("ember") !== false;
  return remembered || onScreen ? (
    <NextStepCardContent {...props} remembered={remembered} />
  ) : null;
});

function NextStepCardContent({
  turn,
  workflowPermanentId,
  chatId,
  captureEvent,
  onShown,
  remembered,
}: Props & { remembered: boolean }) {
  const card = useNextStepCard(turn, workflowPermanentId, remembered);
  const shown = card !== null;
  useLayoutEffect(() => {
    if (!shown) return;
    onShown(turn.turnId);
    return () => onShown(null);
  }, [shown, turn.turnId, onShown]);

  return card ? (
    <NextStepCard
      {...card}
      workflowPermanentId={workflowPermanentId}
      chatId={chatId}
      captureEvent={captureEvent}
    />
  ) : null;
}
