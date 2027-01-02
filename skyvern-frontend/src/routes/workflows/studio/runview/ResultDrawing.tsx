import { type ComponentType, useLayoutEffect, useState } from "react";
import { type BlockInPane, BlockResultPane } from "./BlockResultViews";
import type { ResultDrawingName } from "./blockViews";
import { ActionResult } from "./ActionResult";
import { BrowserTaskResult } from "./BrowserTaskResult";
import { AgentResult } from "./AgentResult";
import { CheckResult } from "./CheckResult";
import { AnswerResult } from "./AnswerResult";
import { OpenedPage } from "./OpenedPage";
import { WaitResult } from "./WaitResult";
import { StopResult } from "./StopResult";
import { SavedFiles } from "./SavedFiles";

const drawings: Record<
  ResultDrawingName,
  ComponentType<{
    result: BlockInPane;
    returnId?: string;
    onReturn: (id: string) => void;
  }>
> = {
  browserTask: BrowserTaskResult,
  action: ActionResult,
  agent: AgentResult,
  check: CheckResult,
  answer: AnswerResult,
  page: OpenedPage,
  wait: WaitResult,
  stop: StopResult,
  file: SavedFiles,
};

export function ResultDrawing({ result }: { result: BlockInPane }) {
  const [returnId, setReturnId] = useState<string>();
  useLayoutEffect(() => {
    if (!result.action) setReturnId(undefined);
  }, [result.action]);
  const draw = result.frame?.draw;
  // A Browser Task lists its files without their pages, so it keeps its screen.
  const name =
    result.pages === "closed" && draw !== "browserTask" ? "file" : draw;
  const Drawing = name ? drawings[name] : BlockResultPane;
  return <Drawing result={result} returnId={returnId} onReturn={setReturnId} />;
}
