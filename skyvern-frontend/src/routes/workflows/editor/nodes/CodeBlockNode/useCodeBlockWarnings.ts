import { useEffect, useState } from "react";

import { getClient, type CredentialGetter } from "@/api/AxiosClient";
import { useCredentialGetter } from "@/hooks/useCredentialGetter";
import type { WorkflowBlock } from "@/routes/workflows/types/workflowTypes";
import { visitWorkflowBlocks } from "@/routes/workflows/workflowBlockUtils";

export type CodeBlockSource = { label: string; code: string };
export type CodeBlockWarning = { label: string; message: string };

// The validation codes that describe a code block without blocking its save.
const WARNING_CODES = new Set(["sensitive_code", "scanner_advisory"]);
const TYPING_PAUSE_MS = 600;
// Blocks that ask within this window share one request.
const BATCH_WINDOW_MS = 50;
// The server reads at most 50 code blocks and 100,000 bytes of draft per check.
const MAX_BLOCKS_PER_CHECK = 50;
const MAX_CODE_BYTES_PER_CHECK = 90_000;
const MAX_REMEMBERED_CHECKS = 200;

type Waiting = {
  code: string;
  bytes: number;
  resolve: (messages: string[]) => void;
  reject: (error: unknown) => void;
};

// What one block adds to the draft: its code as JSON text, and room for the block's other fields.
function draftBytes(code: string): number {
  return new TextEncoder().encode(JSON.stringify(code)).length + 64;
}

const checks = new Map<string, Promise<string[]>>();
const waiting: Waiting[] = [];
let batchTimer: number | null = null;

function sendBatch(credentialGetter: CredentialGetter | null) {
  const batch: Waiting[] = [];
  let bytes = 0;
  while (waiting.length > 0 && batch.length < MAX_BLOCKS_PER_CHECK) {
    const next = waiting[0]!;
    if (batch.length > 0 && bytes + next.bytes > MAX_CODE_BYTES_PER_CHECK)
      break;
    bytes += next.bytes;
    batch.push(waiting.shift()!);
  }
  batchTimer =
    waiting.length > 0
      ? window.setTimeout(() => sendBatch(credentialGetter), 0)
      : null;
  void getClient(credentialGetter)
    .then((client) =>
      client.post("/workflows/validate", {
        title: "Code check",
        workflow_definition: {
          parameters: [],
          blocks: batch.map(({ code }, index) => ({
            block_type: "code",
            label: `block_${index}`,
            code,
          })),
        },
      }),
    )
    .then((response) => {
      const problems = (response.data?.problems ?? []) as Array<{
        block_label?: string | null;
        code: string;
        message: string;
      }>;
      batch.forEach(({ resolve }, index) =>
        resolve(
          problems
            .filter(
              (problem) =>
                problem.block_label === `block_${index}` &&
                WARNING_CODES.has(problem.code),
            )
            .map((problem) => problem.message),
        ),
      );
    })
    .catch((error) => batch.forEach(({ reject }) => reject(error)));
}

// The detector lives on the server, so the editor asks it; the answer depends only on the code.
function checkCode(
  credentialGetter: CredentialGetter | null,
  code: string,
): Promise<string[]> {
  const remembered = checks.get(code);
  if (remembered) return remembered;
  const bytes = draftBytes(code);
  // The server refuses a draft this large, so a block past the limit is not asked about and gets no notice.
  if (bytes > MAX_CODE_BYTES_PER_CHECK) return Promise.resolve([]);
  const check = new Promise<string[]>((resolve, reject) => {
    waiting.push({ code, bytes, resolve, reject });
    batchTimer ??= window.setTimeout(
      () => sendBatch(credentialGetter),
      BATCH_WINDOW_MS,
    );
  });
  // A failed check is asked again the next time the code is shown.
  check.catch(() => checks.delete(code));
  if (checks.size >= MAX_REMEMBERED_CHECKS)
    checks.delete(checks.keys().next().value!);
  checks.set(code, check);
  return check;
}

/** The code blocks of a workflow definition, loop bodies included. */
export function codeBlockSources(
  blocks: Array<WorkflowBlock>,
): CodeBlockSource[] {
  const sources: CodeBlockSource[] = [];
  visitWorkflowBlocks(blocks, (block) => {
    if (block.block_type === "code")
      sources.push({ label: block.label, code: block.code });
  });
  return sources;
}

/** What the server says a person should know about these code blocks before saving them; empty while unknown. */
export function useCodeBlockWarnings(
  blocks: readonly CodeBlockSource[],
): CodeBlockWarning[] {
  const credentialGetter = useCredentialGetter();
  const [shown, setShown] = useState<{
    labels: string;
    warnings: CodeBlockWarning[];
  }>({ labels: "", warnings: [] });
  const sources = blocks.filter((block) => block.code.trim());
  const labels = JSON.stringify(sources.map((block) => block.label));
  const key = JSON.stringify(sources.map(({ label, code }) => [label, code]));

  useEffect(() => {
    const asked = JSON.parse(key) as Array<[string, string]>;
    if (asked.length === 0) return;
    let cancelled = false;
    const timer = window.setTimeout(
      () => {
        void Promise.all(
          asked.map(([label, code]) =>
            checkCode(credentialGetter, code).then((messages) =>
              messages.map((message) => ({ label, message })),
            ),
          ),
        )
          .then((found) => {
            if (!cancelled) setShown({ labels, warnings: found.flat() });
          })
          // No answer means no notice, so a notice about code the person has since changed does not stay up.
          // The save itself is never held back by this check.
          .catch(() => {
            if (!cancelled) setShown({ labels, warnings: [] });
          });
      },
      asked.every(([, code]) => checks.has(code)) ? 0 : TYPING_PAUSE_MS,
    );
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [credentialGetter, key, labels]);

  // While an edit is being checked, the last answer for the same blocks stays up.
  return shown.labels === labels && sources.length > 0 ? shown.warnings : [];
}
