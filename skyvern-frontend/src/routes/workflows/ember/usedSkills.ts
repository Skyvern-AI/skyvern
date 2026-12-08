import type { SkillUseEntry } from "./emberTypes";
import type { TurnNarrativeState } from "./narrativeState";

export type SkillSave = Extract<SkillUseEntry, { kind: "save" }>;

export function usedSkills(turn: TurnNarrativeState) {
  const names = new Set<string>();
  let skyvern = false;
  for (const entry of turn.skillUse ?? []) {
    if (entry.kind !== "load") continue;
    if (entry.name) names.add(entry.name);
    else skyvern = true;
  }
  return { names: [...names], skyvern };
}

// The server gives a "/" pick's load this call id (agent.py _picked_skill_items), so a reloaded
// chat can still show which skill the user picked for the message.
const PICKED_SKILL_CALL_ID_PREFIX = "call_picked_skill_";

export function pickedSkill(turn: TurnNarrativeState): string | null {
  const load = (turn.skillUse ?? []).find(
    (entry) =>
      entry.kind === "load" &&
      entry.toolCallId.startsWith(PICKED_SKILL_CALL_ID_PREFIX),
  );
  return load?.name ?? null;
}

export function skillSaves(turn: TurnNarrativeState): SkillSave[] {
  return (turn.skillUse ?? []).filter(
    (entry): entry is SkillSave => entry.kind === "save",
  );
}

// The save a given save_org_skill call made, or null when it failed or its result has not arrived.
export function skillSave(
  turns: Array<TurnNarrativeState | null | undefined>,
  toolCallId: string,
) {
  for (const turn of turns) {
    const save = turn
      ? skillSaves(turn).find((entry) => entry.toolCallId === toolCallId)
      : undefined;
    if (save) return save;
  }
  return null;
}
