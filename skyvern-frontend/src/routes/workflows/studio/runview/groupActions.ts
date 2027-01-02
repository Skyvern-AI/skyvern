import type { ActionsApiResponse } from "@/api/types";
import type { WorkflowBlockType } from "../../types/workflowTypes";
import { actionLine, actionWords } from "./actionWords";

export type ActionEntry = {
  action: ActionsApiResponse;
  words: ReturnType<typeof actionWords>;
  line: ReturnType<typeof actionLine>;
};

export function actionGroups(
  newestFirst: ActionsApiResponse[],
  blockType: WorkflowBlockType,
) {
  const groups: ActionEntry[][] = [];
  let group: ActionEntry[] = [];
  let filled = false;
  let submitted = false;
  let previousReason: string | null = null;
  for (const action of [...newestFirst].reverse()) {
    const words = actionWords(action, blockType);
    if (
      !group.length ||
      action.action_type === "goto_url" ||
      (submitted && !words.terminal)
    ) {
      group = [];
      groups.push(group);
      filled = false;
      submitted = false;
      previousReason = null;
    }
    const line = actionLine(words, previousReason);
    group.push({ action, words, line });
    if (line.note && !words.failed) previousReason = line.note;
    if (words.field) filled = true;
    if (filled && action.sent_form) submitted = true;
  }
  return groups;
}

export function groupPicture(group: ActionEntry[], activeId: string | null) {
  const newest = [...group].reverse();
  const last = newest.find(({ words }) => !words.terminal) ?? newest[0]!;
  const source = newest.find(({ words }) => words.field)?.action ?? last.action;
  const pictureId =
    source.target_screenshot_artifact_id ?? source.screenshot_artifact_id;
  const selected =
    newest.find(({ action }) => action.action_id === activeId) ??
    newest.find(
      ({ action }) =>
        pictureId &&
        action.target_box &&
        action.target_screenshot_artifact_id === pictureId,
    ) ??
    last;
  return { selected, source };
}
