import type { ComponentType } from "react";
import type { BlockInPane } from "./BlockResultViews";
import type { ResultDrawingName } from "./blockViews";
import { AgentResult } from "./AgentResult";
import { CheckResult } from "./CheckResult";
import { AnswerResult } from "./AnswerResult";
import { OpenedPage } from "./OpenedPage";
import { WaitResult } from "./WaitResult";
import { StopResult } from "./StopResult";
import { SavedFiles } from "./SavedFiles";

const drawings: Record<
  ResultDrawingName,
  ComponentType<{ result: BlockInPane }>
> = {
  agent: AgentResult,
  check: CheckResult,
  answer: AnswerResult,
  page: OpenedPage,
  wait: WaitResult,
  stop: StopResult,
  file: SavedFiles,
};

export function ResultDrawing({ result }: { result: BlockInPane }) {
  if (!result.frame?.draw) return null;
  const Drawing = drawings[result.frame.draw];
  return <Drawing result={result} />;
}
