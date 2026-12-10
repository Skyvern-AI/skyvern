type StoredRequest = Record<string, unknown>;

type DeltaRequest = StoredRequest & {
  previous_artifact_id: string | null;
  new_messages: Array<unknown>;
};

function isDeltaRequest(value: unknown): value is DeltaRequest {
  return (
    typeof value === "object" &&
    value !== null &&
    "previous_artifact_id" in value &&
    Array.isArray((value as StoredRequest).new_messages)
  );
}

/**
 * A request stored as its new messages and a link to the previous turn's request, rebuilt into the full request
 * with every message so far, marked `incomplete` when an earlier link cannot be read. Any other artifact is returned
 * unchanged.
 */
async function assembleLlmRequest(
  stored: unknown,
  fetchArtifactById: (artifactId: string) => Promise<unknown>,
): Promise<unknown> {
  if (!isDeltaRequest(stored)) {
    return stored;
  }
  const parts: Array<Array<unknown>> = [stored.new_messages];
  const seen = new Set<string>();
  let previous = stored.previous_artifact_id;
  let unreadable: string | null = null;
  while (previous && !seen.has(previous)) {
    seen.add(previous);
    const earlier = await fetchArtifactById(previous).catch(() => undefined);
    if (!isDeltaRequest(earlier)) {
      unreadable = previous;
      break;
    }
    parts.unshift(earlier.new_messages);
    previous = earlier.previous_artifact_id;
  }
  const fields: StoredRequest = { ...stored };
  delete fields.previous_artifact_id;
  delete fields.new_messages;
  const assembled = { ...fields, messages: parts.flat() };
  return unreadable
    ? {
        incomplete: `Earlier messages are missing: artifact ${unreadable} could not be read or is archived.`,
        ...assembled,
      }
    : assembled;
}

export { assembleLlmRequest };
