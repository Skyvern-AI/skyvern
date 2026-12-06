import type { TurnNarrativeState } from "./narrativeState";

// Matches the load_skill summaries the backend writes (output_utils._skill_result_summary), which name
// only org and agent skills and say "a Skyvern skill" for everyone skills.
const LOADED_SKILL =
  /^(?:Already loaded|Loaded) (?:skill (.+)|a Skyvern skill)$/;

export function usedSkills(turn: TurnNarrativeState) {
  const names = new Set<string>();
  let skyvern = false;
  for (const entry of [
    ...turn.designActivity,
    ...turn.blocks.flatMap((block) => block.activity),
  ]) {
    if (
      entry.kind !== "tool_result" ||
      entry.toolName !== "load_skill" ||
      !entry.success
    ) {
      continue;
    }
    const match = LOADED_SKILL.exec(entry.text);
    if (!match) continue;
    if (match[1]) names.add(match[1]);
    else skyvern = true;
  }
  return { names: [...names], skyvern };
}

// Matches the save_org_skill summary (output_utils.summarize_tool_result) of an org-wide write that succeeded;
// only org-wide saves ask for approval, so only they have a card.
const SAVED_SKILL = /^Saved organization skill .+ as version (\d+)$/;

// The version the given save_org_skill call wrote, or null when it failed or its result has not arrived.
export function savedSkillVersion(
  turns: Array<TurnNarrativeState | null | undefined>,
  toolCallId: string,
) {
  const id = `tr-${toolCallId}`;
  for (const turn of turns) {
    if (!turn) continue;
    for (const entry of [
      ...turn.designActivity,
      ...turn.blocks.flatMap((block) => block.activity),
    ]) {
      if (entry.kind !== "tool_result" || entry.id !== id) continue;
      const match =
        entry.success && entry.toolName === "save_org_skill"
          ? SAVED_SKILL.exec(entry.text)
          : null;
      return match ? Number(match[1]) : null;
    }
  }
  return null;
}
