export type EmployeeStatus = "training" | "active" | "paused" | "archived";
export type LineHeading = "does" | "asks_first" | "never";

export type ResponsibilityLine = {
  id: string; // stays the same when somebody edits the line
  heading: LineHeading;
  text: string; // one line, not empty
  added_by: "person" | "employee" | "skyvern";
};

export type Responsibilities = {
  version: number;
  lines: ResponsibilityLine[]; // in the order in which the page shows them
  saved_by: string; // a user id, "employee", or "skyvern"
  created_at: string;
};

export type EmployeeActivity = {
  state: "training" | "working" | "waiting" | "asleep" | "paused";
  text: string | null;
  until: string | null; // only for "asleep": when the employee starts again
};

// What an employee can't start without, such as the inbox.
export type EmployeeNeed = {
  kind: "app" | "login";
  app: string | null; // the id in our list of integrations
  what: string;
  button: string;
  ready: boolean;
};

export type Employee = {
  employee_id: string;
  name: string;
  title: string;
  picture_key: string; // one of our ready-made portraits
  role_id: string | null; // the role in the gallery also gives the color
  status: EmployeeStatus;
  activity: EmployeeActivity;
  summary: string | null;
  needs: EmployeeNeed[];
  monthly_budget_credits: number; // 1 credit is $0.001
  credits_used_this_month: number | null;
  reminder_minutes: number;
  cancel_minutes: number;
  time_zone: string;
  signature_says_ai: boolean;
  company_name: string; // the account's name for the second line of the signature
  created_by: string; // a user id
  can_change: boolean; // may the person who's signed in change this employee?
  created_at: string;
  started_at: string | null;
  responsibilities: Responsibilities; // the newest version
};

export type EmployeeQuestion = {
  question_id: string;
  employee_id: string;
  case_id: string;
  kind:
    | "step"
    | "website"
    | "address"
    | "login"
    | "responsibilities_change"
    | "free"
    | "budget";
  text: string;
  detail: string | null;
  yes_label: string | null; // null when the answer is words instead of a yes
  link_label: string | null; // the link opens the case
  step: Record<string, unknown> | null;
  status: "open" | "yes" | "no" | "answered" | "expired" | "replaced";
  can_answer: boolean;
  created_at: string;
  expires_at: string | null;
  answered_by: string | null;
  answered_at: string | null;
};

export type EmployeeEntry = {
  entry_id: string;
  case_id: string;
  case_title: string | null; // null for the chat with a person
  kind:
    | "message"
    | "email_in"
    | "email_out"
    | "step"
    | "held"
    | "agent_started"
    | "agent_finished"
    | "question"
    | "answer"
    | "responsibilities_changed"
    | "login_missing";
  written_by: string; // a user id, "employee", "skyvern", or "outside"
  text: string | null;
  data: Record<string, unknown> | null;
  status: "started" | "done" | "failed" | null; // only for a step
  workflow_run_id: string | null;
  created_at: string;
};

// Either `description` or `lines`, never both.
export type TrainRequest = {
  description?: string; // what somebody typed
  lines?: { heading: LineHeading; text: string }[]; // from the gallery
  role_id?: string; // from the gallery
  title?: string; // from the gallery
  name?: string;
  picture_key?: string;
  time_zone: string; // the browser's own
};

// As the server stores a name, a role, and a line.
export function oneLine(text: string): string {
  return text.replace(/[\s\p{Cc}]+/gu, " ").trim();
}
