import type { Edge } from "@xyflow/react";

import {
  hasLoop,
  resolveConditionalMergeEdges,
} from "../conditionalMergeEdges";
import type { WorkflowBlock } from "../types/workflowTypes";
import type { AppNode, WorkflowBlockNode } from "./nodes";
import { isConditionalNode } from "./nodes/ConditionalNode/types";
import {
  getConditionalBranchNodeSequence,
  isSyntheticEdge,
  validateWorkflowBlocks,
} from "./workflowEditorUtils";

/** Where a step or a branch leads, by the ids of steps and branches. */
export type Links = Map<string, string | null>;

/** A link as it was loaded. It counts as long as its line on the canvas stays the same. */
export type LoadedLink = {
  /** The step or the branch that leads on. */
  from: string;
  /** Where its line on the canvas led. */
  drawn: string | null;
  /** The target that it is stored with. */
  stored: string | null;
  /** Where a run goes. Only a link that the canvas can't show has it. */
  runs?: string | null;
};

/** The steps of the top level or of one loop, in the order of their list. */
export type StepList = {
  steps: Array<WorkflowBlockNode>;
  loop: string | null;
  /** The step that always runs at the end. */
  finalId: string | null;
};

type Picture = {
  /** A step leads to a step or to the branch that it ends, a branch to its first step. */
  lines: Links;
  /** The next step that each line leads to in the end. */
  shown: Links;
};

export const branchesOf = (step: WorkflowBlockNode) =>
  isConditionalNode(step) ? step.data.branches : [];

const branchOf = (edge: Edge): string | null =>
  (edge.data as { conditionalBranchId?: string } | undefined)
    ?.conditionalBranchId ?? null;

/** What the canvas holds. With `isVisible`, lines to a step of another branch are left out: no branch shows them. */
export function pictureOf(
  steps: Array<WorkflowBlockNode>,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
  isVisible = false,
): Picture {
  const homes = new Map(
    steps.map(({ id, data }) => [id, data.conditionalBranchId ?? null]),
  );
  const conditionalOf = new Map(
    steps.flatMap((step) =>
      branchesOf(step).map(({ id }) => [id, step.id] as const),
    ),
  );
  const startOf = new Map(
    nodes
      .filter(({ type }) => type === "start")
      .map(({ id, parentId }) => [parentId, id]),
  );
  const linesFrom = new Map<string, Array<Edge>>();
  for (const edge of edges) {
    if (isSyntheticEdge(edge)) continue;
    linesFrom.set(edge.source, [...(linesFrom.get(edge.source) ?? []), edge]);
  }

  const lines: Links = new Map();
  for (const [id, branch] of homes) {
    // A step that two branches share has a line for each, and the canvas shows the one of its own branch.
    const own = linesFrom.get(id) ?? [];
    const line = own.find((edge) => branchOf(edge) === branch) ?? own[0];
    const home = homes.get(line?.target ?? "");
    const isLine = isVisible ? home === branch : home !== undefined;
    lines.set(id, line && isLine ? line.target : branch);
  }

  const behind = new Map<string, string>();
  const follow = (from: string): string | null => {
    const seen = new Set<string>();
    let to = lines.get(from) ?? (conditionalOf.has(from) ? from : null);
    while (to !== null && conditionalOf.has(to)) {
      if (seen.has(to)) return null;
      seen.add(to);
      to = behind.get(to) ?? lines.get(conditionalOf.get(to)!) ?? null;
    }
    return to;
  };

  for (const step of steps) {
    for (const { id: branch } of branchesOf(step)) {
      const own = getConditionalBranchNodeSequence(
        step.id,
        branch,
        nodes,
        edges,
      ).map(({ id }) => id);
      const heads = (linesFrom.get(startOf.get(step.id) ?? "") ?? [])
        .filter((edge) => branchOf(edge) === branch && homes.has(edge.target))
        .map(({ target }) => target);
      const [first] = own;
      // A branch can lead to a step of another branch, and the canvas can't show it there.
      const shared = isVisible ? null : heads.find((id) => id !== first);
      if (first && shared && heads.includes(first)) {
        // Somebody added steps to a branch that looked empty: they stand in front of the hidden step.
        lines.set(branch, first);
        lines.set(own[own.length - 1]!, branch);
        behind.set(branch, shared);
      } else {
        lines.set(branch, shared ?? first ?? null);
      }
    }
  }
  return {
    lines,
    shown: new Map([...lines.keys()].map((from) => [from, follow(from)])),
  };
}

/** Leads the open ends of branches on, as the runtime does. `""` is an end that stays one. */
function joinedLinks(steps: Array<WorkflowBlockNode>, links: Links): Links {
  const labels = new Map(steps.map(({ id, data }) => [id, data.label]));
  const ids = new Map(steps.map(({ id, data }) => [data.label, id]));
  const targetOf = (from: string) => {
    const to = links.get(from) ?? null;
    return to && (labels.get(to) ?? null);
  };
  const next: Links = new Map(
    steps.map(({ id, data }) => [data.label, targetOf(id)]),
  );
  const conditionals = steps.filter(isConditionalNode);
  resolveConditionalMergeEdges(
    conditionals.map(({ data }) => data.label),
    {
      labels: new Set(next.keys()),
      branches: new Map(
        conditionals.map(({ data }) => [
          data.label,
          data.branches.map(({ id }) => targetOf(id)),
        ]),
      ),
    },
    next,
  );
  return new Map(
    [...next].map(([label, to]) => [ids.get(label)!, to && ids.get(to)!]),
  );
}

/** Where the runtime leads each step and each branch of the list. */
function runLinks({ steps, loop, finalId }: StepList, links: Links): Links {
  // The final step runs by itself: no other step leads to it.
  const running = steps.filter(({ id }) => id !== finalId);
  const targets: Links = new Map(
    [...links].map(([id, to]) => [id, to === finalId ? null : to]),
  );
  const next = joinedLinks(running, targets);
  const runs: Links = new Map(
    [...next].map(([id, to]) => [id, to || null] as const),
  );
  for (const step of running) {
    for (const { id } of branchesOf(step)) {
      // An empty branch ends the round of a loop. At the top level the run goes on after the if/else.
      runs.set(
        id,
        targets.get(id) || (loop === null ? next.get(step.id) : null) || null,
      );
    }
  }
  for (const step of steps.filter(({ id }) => id === finalId)) {
    for (const { id } of [step, ...branchesOf(step)]) {
      runs.set(id, links.get(id) || null);
    }
  }
  return runs;
}

/** The server's check misses a circle over an empty branch, and then every run fails. */
function goesRound(list: StepList, links: Links): boolean {
  const runs = runLinks(list, links);
  return hasLoop(
    {
      labels: new Set(list.steps.map(({ id }) => id)),
      branches: new Map(
        list.steps
          .filter(isConditionalNode)
          .map(({ id, data }) => [
            id,
            data.branches.map((branch) => runs.get(branch.id) ?? null),
          ]),
      ),
    },
    runs,
  );
}

function isAccepted({ steps, loop, finalId }: StepList, links: Links): boolean {
  const labels = new Map(steps.map(({ id, data }) => [id, data.label]));
  const labelOf = (from: string | null) => {
    const to = from && links.get(from);
    return to ? labels.get(to) : to;
  };
  try {
    validateWorkflowBlocks(
      steps.map((step) => ({
        label: step.data.label,
        block_type: isConditionalNode(step) ? "conditional" : "wait",
        continue_on_failure: step.data.continueOnFailure,
        next_block_label: labelOf(step.id),
        branch_conditions: branchesOf(step).map(({ id }) => ({
          next_block_label: labelOf(id),
        })),
      })) as unknown as Array<WorkflowBlock>,
      loop,
      finalId && labels.get(finalId),
    );
    return true;
  } catch {
    return false;
  }
}

/** The lines of a list. The final step leads to itself, so that another choice of it is an edit. */
const linesOf = ({ finalId }: StepList, { lines }: Picture): Links =>
  new Map([...lines].map(([from, to]) => [from, from === finalId ? from : to]));

/** The links of a save: as they are stored where nobody edited them, else as the canvas shows them. */
export function savedLinks(
  list: StepList,
  nodes: Array<AppNode>,
  edges: Array<Edge>,
): Links {
  const picture = pictureOf(list.steps, nodes, edges);
  const links = linksFor(list, picture);
  if (links) return links;
  if (!goesRound(list, picture.shown)) return picture.shown;
  // A line that no branch shows can close a circle. The server refuses a circle of the other lines.
  const visible = pictureOf(list.steps, nodes, edges, true);
  return linksFor(list, visible) ?? visible.shown;
}

/** Links that the server takes. After an edit, no run goes round in them either. */
function linksFor(list: StepList, picture: Picture): Links | null {
  const { shown } = picture;
  const lines = linesOf(list, picture);
  const before = list.steps.flatMap((step) => step.data.loadedLinks ?? []);
  const loaded = before.filter(
    ({ from, drawn, stored }) =>
      lines.get(from) === drawn && (!stored || lines.has(stored)),
  );
  const unedited = new Set(loaded.map(({ from }) => from));
  // A removed branch has no line any more, only the link that it was loaded with.
  const isBranchGone = before.some(({ from }) => !lines.has(from));
  const isUntouched = unedited.size === lines.size && !isBranchGone;
  const isHidden = ({ runs }: LoadedLink) => runs !== undefined;
  const stepIds = new Set(list.steps.map(({ id }) => id));
  const openEnds = [...lines.keys()].filter(
    (from) => !stepIds.has(lines.get(from) ?? ""),
  );
  const newEnds = openEnds.filter((from) => !unedited.has(from));
  const openSteps = openEnds.filter((from) => stepIds.has(from));
  const conditionals = new Set(
    list.steps.filter(isConditionalNode).map(({ id }) => id),
  );
  // Only the open ends of its branches follow the next step of an if/else itself.
  const hiddenWays = loaded.filter(
    ({ from, runs }) => runs && stepIds.has(runs) && !conditionals.has(from),
  );

  const bestWith = (
    hidden: Array<LoadedLink>,
    needsOne: boolean,
  ): { links: Links; wrong: number } | null => {
    const links = new Map(shown);
    const wanted = new Map(
      [...shown].map(([from, to]) => [from, to === list.finalId ? null : to]),
    );
    for (const { from, stored } of [
      ...loaded.filter((link) => !isHidden(link)),
      ...hidden,
    ]) {
      links.set(from, stored);
    }
    for (const { from, stored, runs } of hidden) {
      if (isUntouched) wanted.set(from, runs ?? null);
      // After an edit an open end stays open: the runtime leads it on.
      else if (stored && stored !== list.finalId) wanted.set(from, stored);
      else wanted.delete(from);
    }
    // The next step after an if/else also leads its open branches on, so it comes first.
    for (;;) {
      const runs = runLinks(list, links);
      const wrong = [...wanted].filter(
        ([from, to]) => runs.get(from) !== to && links.get(from) !== to,
      );
      if (wrong.length === 0) break;
      const first = wrong.filter(([from]) => conditionals.has(from));
      for (const [from, to] of first.length > 0 ? first : wrong) {
        links.set(from, to);
      }
    }
    if (list.finalId) {
      links.set(list.finalId, null);
      wanted.delete(list.finalId);
    }
    const open = (ends: Array<string>) =>
      new Map([...links, ...ends.map((from) => [from, null] as const)]);
    const tries = [
      links,
      // The server can miss the way from an empty branch to the step after the if/else.
      new Map([...links, ...[...wanted].filter(([, to]) => to)]),
      // Once a branch is gone, an open end can miss a way that the canvas can't show.
      ...(isBranchGone
        ? [
            new Map([
              ...links,
              ...hidden
                .filter((link) => hiddenWays.includes(link))
                .map(({ from, runs }) => {
                  // A way over the next step of an if/else leads to the one that it has now.
                  const via = before.find(
                    (link) =>
                      conditionals.has(link.from) && link.stored === runs,
                  );
                  return [
                    from,
                    (via ? links.get(via.from) : runs) ?? null,
                  ] as const;
                }),
            ]),
          ]
        : []),
      // A written end of a branch can close a circle that the runtime leaves open.
      open(newEnds),
      open(openSteps),
      open(openEnds),
    ];
    const bestOf = (ways: Array<Links>) =>
      ways
        .filter(
          (links) =>
            isAccepted(list, links) && (isUntouched || !goesRound(list, links)),
        )
        .map((links) => {
          const runs = runLinks(list, links);
          const wrong = [...wanted].filter(
            ([from, to]) => runs.get(from) !== to,
          );
          // The canvas can't show that a hidden way is lost, so one counts more than all that it shows.
          const lost = hiddenWays.filter(({ from, runs: before }) => {
            const now = runs.get(from);
            return now !== before && (!now || unedited.has(now));
          });
          return { links, wrong: wrong.length + lost.length * lines.size };
        })
        .reduce<{ links: Links; wrong: number } | null>(
          (best, now) => (best && best.wrong <= now.wrong ? best : now),
          null,
        );
    const found = bestOf(tries);
    if (found || !needsOne) return found;
    // As a last resort one if/else gives up its next step, so that its open branches end there.
    return bestOf([...conditionals].map((id) => open([...newEnds, id])));
  };

  // An edit can make a hidden link impossible, or a hidden link would lead an edited step on: the others stay.
  const hidden = loaded.filter(isHidden);
  let kept = hidden;
  let best = bestWith(kept, true);
  for (const link of hidden) {
    if (best?.wrong === 0) break;
    const rest = kept.filter((other) => other !== link);
    const now = bestWith(rest, !best);
    if (best && (!now || now.wrong >= best.wrong)) continue;
    kept = rest;
    best = now;
  }
  return best?.links ?? null;
}

/** The links of a list as they were loaded, for the steps on the canvas. */
export function loadedLinksOf(
  list: StepList,
  links: Links,
  picture: Picture,
): Array<LoadedLink> {
  const storedRuns = runLinks(list, links);
  return [...linesOf(list, picture)].map(([from, drawn]) => {
    const stored = links.get(from) ?? null;
    const runs = storedRuns.get(from) ?? null;
    const to = picture.shown.get(from) ?? null;
    const isHidden =
      (stored && stored !== to) || runs !== (to === list.finalId ? null : to);
    return { from, drawn, stored, ...(isHidden && { runs }) };
  });
}
