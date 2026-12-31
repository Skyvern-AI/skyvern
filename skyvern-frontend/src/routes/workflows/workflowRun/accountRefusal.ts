export type AccountRefusal = { title: string; cause: string; fix: string };

const TITLE = "Couldn't use the Google account";
const WAYS =
  "Fix: pick one that everyone in your organization can use, or ask its owner to share it, or to save the workflow and run it in the app.";
// The server ends with its earlier wording, for programs that look for it. The box leaves it out.
const EARLIER_WORDING =
  /^credential_id '.+' can't be used by this run: this Google account is personal, .+ on the Integrations page\.$/;

export function parseAccountRefusal(
  reason: string | null | undefined,
): AccountRefusal | null {
  if (!reason) return null;
  // Some blocks store their line breaks as "\n". In the other texts these characters belong to a name.
  const text = reason.includes("\n") ? reason : reason.replace(/\\n/g, "\n");
  const [title, ways, account, earlier, ...more] = text
    .trim()
    .replace(
      /^(?:\w+ block (?:failed\. failure reason|terminated\. Reason):\s*)+/i,
      "",
    )
    .replace(
      /^Failed to (?:upload file to [^:\n]+|download file from Google Drive|send downloaded file\(s\) to [^:\n]+): /,
      "",
    )
    .replace(/ Nothing was (?:changed|sent)\.$/, "")
    .split(/\r?\n/);
  const [, name, owner] =
    /^Account: “(.+)”, connected by (.+) for their own runs only\.$/.exec(
      account ?? "",
    ) ?? [];
  if (
    title !== `${TITLE}.` ||
    ways !== WAYS ||
    !name ||
    !EARLIER_WORDING.test(earlier ?? "") ||
    more.length
  )
    return null;
  const person = owner === "its owner" ? null : owner;
  return {
    title: `${TITLE} “${name}”`,
    cause: person
      ? `${person} connected it for their own runs only.`
      : "The person who connected it keeps it for their own runs.",
    // The box leaves out the last way, which is for readers of the plain text, such as the agent of a later step.
    fix: `pick an account that everyone in your organization can use, or ask ${person ?? "that person"} to share this one.`,
  };
}
