import { isMaskedValue } from "../../workflowRun/secretMarkers";
import { isEmptyRunValue } from "../runProjections";
import { ActionGroups } from "./ActionGroups";
import { ActionDetail } from "./ActionResult";
import { ActionPicture } from "./ActionPicture";
import { canCopy, HIDDEN, safeSentence, safeWords } from "./actionWords";
import { AnswerText } from "./AgentResult";
import { filledIn } from "./blockResult";
import { type BlockInPane, Files } from "./BlockResultViews";
import { LargeResult } from "./LargeResult";
import { LoginAnswer } from "./LoginAnswer";
import { actionShot } from "./pictureCrop";
import { pageAddress } from "./stepAnswers";
import { StepFailure } from "./StepFailure";

function LastPage({
  result,
  address,
}: {
  result: BlockInPane;
  address: string | null;
}) {
  const { block, runOver, view } = result;
  const blockId = block.workflow_run_block_id;
  const newest = block.actions?.find((action) => action.screenshot_artifact_id);
  const targetId =
    view?.failed && block.block_type === "login"
      ? block.actions?.find((action) => action.target_box)
          ?.target_screenshot_artifact_id
      : null;
  const formBoxes = targetId
    ? block.actions?.flatMap((action) =>
        action.target_screenshot_artifact_id === targetId && action.target_box
          ? [action.target_box]
          : [],
      )
    : undefined;
  const props = {
    address,
    hostOnly: result.hidesAddress || isMaskedValue(address),
    label: "Show the whole page",
    running: !runOver,
    height: formBoxes?.length ? 300 : view?.failed ? undefined : 260,
    formBoxes,
  };
  const blockPage = (
    <ActionPicture
      {...props}
      selection={{
        kind: "block",
        workflowRunBlockId: blockId,
        blockType: block.block_type,
        failed: view?.failed,
        newestActionScreenshotId: newest?.screenshot_artifact_id,
      }}
    />
  );
  return newest && !view?.failed ? (
    <ActionPicture
      {...props}
      selection={actionShot(newest, blockId)}
      fallback={blockPage}
    />
  ) : (
    blockPage
  );
}

export function BrowserTaskResult({
  result,
  returnId,
}: {
  result: BlockInPane;
  returnId?: string;
}) {
  const { block, definition, view } = result;
  if (!view) return null;
  const login = block.block_type === "login";
  const actions = block.actions?.filter(
    (action) => action.action_type !== "complete",
  );
  const single = !login && actions?.length === 1 ? actions[0] : null;
  const address =
    pageAddress(block, definition) ??
    (definition?.block_type === "login" ? filledIn(definition.url) : null);
  const files = view.made.flatMap((part) =>
    part.kind === "files"
      ? part.files.map((file) => ({
          ...file,
          name: safeWords(file.name) ?? "File",
          note: safeWords(file.note),
        }))
      : [],
  );
  const hasValues = !isEmptyRunValue(view.value);
  const answer = safeSentence(view.sentence) ?? HIDDEN;
  return (
    <div className="flex size-full min-w-0 flex-col gap-7 overflow-y-auto overflow-x-hidden p-6 text-foreground">
      {login ? (
        <LoginAnswer result={result} address={address} />
      ) : view.failed ? (
        <StepFailure
          status={block.status}
          reason={answer}
          detail={safeSentence(view.detail)}
        />
      ) : single && !block.finish_reason ? null : (
        <AnswerText text={answer} copy={canCopy(answer)} />
      )}
      {!login && files.length > 0 && (
        <div className="shrink-0">
          <Files large files={files} blockId={block.workflow_run_block_id} />
        </div>
      )}
      {!login && hasValues && <LargeResult value={view.value} />}
      {single ? (
        <ActionDetail
          action={single}
          blockType={block.block_type}
          blockId={block.workflow_run_block_id}
          last
          running={!result.runOver}
        />
      ) : (
        <>
          {(login || (!files.length && !hasValues)) && (
            <LastPage result={result} address={address} />
          )}
          <ActionGroups
            block={block}
            runOver={result.runOver}
            returnId={returnId}
          />
        </>
      )}
    </div>
  );
}
