import { useOpenTriggers } from "@/routes/workflows/studio/useStudioPanes";
import type { NextStepWayProps } from "@/store/PageSlots";

import { inputNames } from "./nextStepInputs";
import { Act, Say } from "./nextStepParts";

type Props = Pick<NextStepWayProps, "mainLabel" | "onChosen"> & {
  missing: ReadonlyArray<string>;
};

export function NextStepInTriggers({ missing, mainLabel, onChosen }: Props) {
  const { available, open } = useOpenTriggers();
  return (
    <>
      {missing.length ? (
        <Say>This needs your value for {inputNames(missing)}.</Say>
      ) : null}
      {available ? (
        <Act
          variant={mainLabel ? "default" : "outline"}
          onClick={() => {
            onChosen();
            open(null);
          }}
        >
          Set it up in Triggers
        </Act>
      ) : null}
    </>
  );
}
