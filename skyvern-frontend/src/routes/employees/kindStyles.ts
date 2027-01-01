export type RoleKind =
  | "Customer service"
  | "Sales"
  | "Marketing"
  | "Finance"
  | "HR"
  | "Purchasing"
  | "Operations"
  | "Compliance"
  | "IT"
  | "Research";

const sky = {
  stage: "bg-sky-50 dark:bg-sky-400/15",
  ink: "text-sky-700 dark:text-sky-300",
};

export const KIND_STYLES: Record<RoleKind, { stage: string; ink: string }> = {
  "Customer service": {
    stage: "bg-teal-50 dark:bg-teal-400/15",
    ink: "text-teal-700 dark:text-teal-300",
  },
  Sales: {
    stage: "bg-indigo-50 dark:bg-indigo-400/15",
    ink: "text-indigo-700 dark:text-indigo-300",
  },
  Marketing: sky,
  Finance: {
    stage: "bg-amber-50 dark:bg-amber-400/15",
    ink: "text-amber-800 dark:text-amber-300",
  },
  HR: {
    stage: "bg-violet-50 dark:bg-violet-400/15",
    ink: "text-violet-700 dark:text-violet-300",
  },
  Purchasing: {
    stage: "bg-rose-50 dark:bg-rose-400/15",
    ink: "text-rose-700 dark:text-rose-300",
  },
  Operations: {
    stage: "bg-green-50 dark:bg-green-400/15",
    ink: "text-green-700 dark:text-green-300",
  },
  Compliance: {
    stage: "bg-fuchsia-50 dark:bg-fuchsia-400/15",
    ink: "text-fuchsia-700 dark:text-fuchsia-300",
  },
  IT: {
    stage: "bg-cyan-50 dark:bg-cyan-400/15",
    ink: "text-cyan-700 dark:text-cyan-300",
  },
  Research: sky,
};

const portraitKinds = new Map<string, RoleKind>([
  ["theo", "Purchasing"],
  ["ines", "Finance"],
  ["omar", "Sales"],
  ["june", "HR"],
  ["felix", "Marketing"],
  ["nina", "Customer service"],
]);

export function employeeStyle(pictureKey: string, kind?: RoleKind) {
  return KIND_STYLES[
    kind ?? portraitKinds.get(pictureKey) ?? "Customer service"
  ];
}
