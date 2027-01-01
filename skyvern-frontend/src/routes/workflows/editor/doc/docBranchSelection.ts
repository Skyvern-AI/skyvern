import type { DocBranch, DocItem } from "./buildDocTree";

export const docBranchSelection = (
  item: Extract<DocItem, { kind: "conditional" }>,
  selectedId: string | undefined,
): DocBranch =>
  item.branches.find((b) => b.branchId === selectedId) ?? item.branches[0]!;
