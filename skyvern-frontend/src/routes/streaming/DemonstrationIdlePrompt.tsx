import { useEffect, useState } from "react";

import { useRecordingLauncherStore } from "@/store/useRecordingLauncherStore";
import { DemonstrationHintCard } from "./DemonstrationHintCard";

const DEMONSTRATION_IDLE_PROMPT_MS = 20_000;

export function DemonstrationIdlePrompt({
  browserSessionId,
}: {
  browserSessionId: string;
}) {
  const recording = useRecordingLauncherStore(
    (state) =>
      state.demonstrationRecordingBrowserSessionId === browserSessionId,
  );
  const demonstrationOpen = useRecordingLauncherStore(
    (state) => state.demonstration !== null,
  );
  const actionCount = useRecordingLauncherStore(
    (state) => state.demonstration?.actionCount ?? 0,
  );
  const [idle, setIdle] = useState(false);
  const [dismissed, setDismissed] = useState(false);

  useEffect(() => {
    setIdle(false);
    if (!recording || actionCount < 1) return;
    const timer = setTimeout(() => setIdle(true), DEMONSTRATION_IDLE_PROMPT_MS);
    return () => clearTimeout(timer);
  }, [recording, actionCount]);

  useEffect(() => {
    if (!demonstrationOpen) setDismissed(false);
  }, [demonstrationOpen]);

  if (!recording) return null;

  return (
    // Stays mounted while recording so screen readers announce the prompt when it appears.
    <div
      role="status"
      className="pointer-events-none absolute bottom-3 left-3 z-20 max-w-[min(20rem,calc(100%-1.5rem))]"
    >
      {idle && !dismissed ? (
        <DemonstrationHintCard
          title="Done showing the task?"
          body="Press Finish and build in the chat and Ember will build the automation."
          onDismiss={() => setDismissed(true)}
        />
      ) : null}
    </div>
  );
}
