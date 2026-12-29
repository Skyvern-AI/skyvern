export type MergeGraph = {
  labels: Set<string>;
  branches: Map<string, Array<string | null>>;
};

function reachableLabels(
  starts: Iterable<string | null | undefined>,
  graph: MergeGraph,
  nextMap: Map<string, string | null>,
  seen: Set<string> = new Set(),
): Set<string> {
  const pending = [...starts];
  while (pending.length > 0) {
    const label = pending.pop();
    if (label == null || seen.has(label) || !graph.labels.has(label)) continue;
    seen.add(label);
    const targets = graph.branches.get(label);
    if (targets) {
      pending.push(...targets);
      continue;
    }
    pending.push(nextMap.get(label));
  }
  return seen;
}

function linkBranchTails(
  conditionals: Array<string>,
  graph: MergeGraph,
  nextMap: Map<string, string | null>,
  skipReached: boolean,
): Set<string> {
  const skipped = new Set<string>();
  const reach = new Map<string, Set<string>>();
  let changed = true;
  while (changed) {
    changed = false;
    for (const label of conditionals) {
      const successor = nextMap.get(label);
      if (!successor) continue;
      for (const target of graph.branches.get(label)!) {
        if (!target || target === successor) continue;
        let cur: string | null | undefined = target;
        const visited = new Set<string>();
        while (cur && graph.labels.has(cur) && !visited.has(cur)) {
          if (cur === successor) break;
          visited.add(cur);
          const nxt = nextMap.get(cur);
          if (nxt == null) {
            if (skipReached) {
              if (!reach.has(successor)) {
                reach.set(
                  successor,
                  reachableLabels([successor], graph, nextMap),
                );
              }
              if (reach.get(successor)!.has(cur)) {
                skipped.add(label);
                break;
              }
            }
            nextMap.set(cur, successor);
            changed = true;
            if (skipReached && !graph.branches.has(cur)) {
              for (const reached of reach.values()) {
                if (reached.has(cur)) {
                  reachableLabels([successor], graph, nextMap, reached);
                }
              }
            }
            break;
          }
          cur = nxt;
        }
      }
    }
  }
  return skipped;
}

export function hasLoop(
  graph: MergeGraph,
  nextMap: Map<string, string | null>,
) {
  const successors = (label: string) =>
    (graph.branches.get(label) ?? [nextMap.get(label)]).filter(
      (target): target is string => !!target && graph.labels.has(target),
    );
  const state = new Map<string, 1 | 2>();
  for (const root of graph.labels) {
    if (state.has(root)) continue;
    state.set(root, 1);
    const stack: Array<[string, Array<string>]> = [[root, successors(root)]];
    while (stack.length > 0) {
      const [label, pending] = stack[stack.length - 1]!;
      const target = pending.shift();
      if (target === undefined) {
        state.set(label, 2);
        stack.pop();
      } else if (state.get(target) === 1) {
        return true;
      } else if (!state.has(target)) {
        state.set(target, 1);
        stack.push([target, successors(target)]);
      }
    }
  }
  return false;
}

// Same bound as the runtime's _SKIP_PATH_WORK_LIMIT, past which it keeps every merge link.
const SKIP_PATH_WORK_LIMIT = 1_000_000;

// Port of the runtime's resolve_conditional_merge_edges: points each branch's null-ended last block at its
// conditional's next, in place, skipping a link the next already reaches when linking all of them leaves a loop.
export function resolveConditionalMergeEdges(
  conditionals: Array<string>,
  graph: MergeGraph,
  nextMap: Map<string, string | null>,
): boolean {
  let resolved = new Map(nextMap);
  linkBranchTails(conditionals, graph, resolved, false);
  let edgeCount = graph.labels.size;
  for (const label of conditionals) {
    edgeCount += graph.branches.get(label)!.length;
  }
  if (
    !hasLoop(graph, resolved) ||
    conditionals.length * edgeCount > SKIP_PATH_WORK_LIMIT
  ) {
    resolved.forEach((next, label) => nextMap.set(label, next));
    return false;
  }
  resolved = new Map(nextMap);
  const skipped = linkBranchTails(conditionals, graph, resolved, true);
  if (skipped.size > 0) {
    const reach = new Map(
      conditionals.map((label) => [
        label,
        reachableLabels(graph.branches.get(label)!, graph, nextMap),
      ]),
    );
    const involved = new Set(skipped);
    for (const label of skipped) {
      reach.get(label)!.forEach((reached) => involved.add(reached));
    }
    for (const [label, reached] of reach) {
      if ([...skipped].some((s) => reached.has(s))) involved.add(label);
    }
    const slots = conditionals
      .map((label, i) => (involved.has(label) ? i : -1))
      .filter((i) => i >= 0);
    const byReach = slots
      .map((i) => conditionals[i]!)
      .sort(
        (a, b) =>
          reach.get(b)!.size - reach.get(a)!.size ||
          (a < b ? -1 : a > b ? 1 : 0),
      );
    const reordered = [...conditionals];
    slots.forEach((slot, i) => {
      reordered[slot] = byReach[i]!;
    });
    resolved = new Map(nextMap);
    linkBranchTails(reordered, graph, resolved, true);
  }
  resolved.forEach((next, label) => nextMap.set(label, next));
  return skipped.size > 0;
}
