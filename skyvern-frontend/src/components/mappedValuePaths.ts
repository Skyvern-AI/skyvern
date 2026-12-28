const REFERENCE = /\{\{\s*([A-Za-z_][\w.[\]]*)\s*\}\}/g;
const WHOLE_REFERENCE = new RegExp(String.raw`^\s*${REFERENCE.source}\s*$`);

export function references(value: string): string[] {
  return [...new Set([...value.matchAll(REFERENCE)].map((match) => match[1]!))];
}

export function wholeReference(value: string): string | undefined {
  const match = WHOLE_REFERENCE.exec(value);
  return match?.[1];
}
