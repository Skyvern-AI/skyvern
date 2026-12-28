type ModelOption = { value: string; label: string; badge?: string };

function squash(text: string): string {
  return text.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
}

// Every typed word must appear in the name or the id; punctuation is ignored so "gpt5.6" finds "gpt-5.6".
// An exact name or id comes first, because Enter picks the first match.
function filterModelOptions(
  options: Array<ModelOption>,
  query: string,
): Array<ModelOption> {
  const words = query.split(/\s+/).map(squash).filter(Boolean);
  if (words.length === 0) return options;
  const matches = options.filter((option) => {
    const text = `${squash(option.label)} ${squash(option.value)}`;
    return words.every((word) => text.includes(word));
  });
  const typed = squash(query);
  const isExact = (option: ModelOption) =>
    squash(option.value) === typed || squash(option.label) === typed;
  return [
    ...matches.filter(isExact),
    ...matches.filter((option) => !isExact(option)),
  ];
}

export { filterModelOptions, type ModelOption };
