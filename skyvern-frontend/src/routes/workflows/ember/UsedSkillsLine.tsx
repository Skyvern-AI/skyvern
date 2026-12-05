import { Fragment } from "react";
import { TURN_ROW_INSET } from "./cards/cardLayout";
import type { TurnNarrativeState } from "./narrativeState";
import { usedSkills } from "./usedSkills";

export function UsedSkillsLine({ turn }: { turn: TurnNarrativeState }) {
  const { names, skyvern } = usedSkills(turn);
  if (names.length === 0 && !skyvern) return null;
  const parts = [
    ...names.map((name) => (
      <code key={name} className="font-mono text-foreground">
        {name}
      </code>
    )),
    ...(skyvern ? [<span key="skyvern">a Skyvern skill</span>] : []),
  ];
  return (
    <p className={`${TURN_ROW_INSET} text-xs text-muted-foreground`}>
      Used skills:{" "}
      {parts.map((part, index) => (
        <Fragment key={index}>
          {index === 0 ? "" : index === parts.length - 1 ? " and " : ", "}
          {part}
        </Fragment>
      ))}
    </p>
  );
}
