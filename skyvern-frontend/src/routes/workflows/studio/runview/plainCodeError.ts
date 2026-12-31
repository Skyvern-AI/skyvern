import type { CodeBlockFailure } from "../../workflowRun/codeBlockFailure";
import { isMaskedValue } from "../../workflowRun/secretMarkers";

function namedTarget(line: string) {
  const matches = [
    ...line.matchAll(
      /\b(?:get_by_role\(\s*["'][^"']+["']\s*,\s*name\s*=\s*|get_by_(?:text|label|placeholder)\(\s*|(?:click|fill)\(\s*(?=["']text=))(["'])([^"'\\]+)\1\s*(?=[,)])/g,
    ),
  ];
  if (matches.length !== 1) return null;
  const match = matches[0];
  const value = match?.[2];
  return match?.[0].startsWith("get_by_") ? value : value?.slice(5);
}

export function plainCodeError(failure: CodeBlockFailure, line: string | null) {
  const { title, message, exceptionClass } = failure;
  if (failure.kind === "declared" || isMaskedValue(message)) return title;
  if (line && failure.kind === "browser") {
    const duration = title.match(/ within ([\d.]+ (?:milli)?seconds?)$/)?.[1];
    const target = namedTarget(line);
    if (duration && target && !isMaskedValue(target)) {
      const action = line.match(/\b(click|fill)\s*\(/)?.[1];
      const bare = title.startsWith("A browser operation ");
      if (title.startsWith("A click ") || (bare && action === "click")) {
        return `The click on “${target}” did not go through within ${duration}`;
      }
      if (title.startsWith("Filling in ") || (bare && action === "fill")) {
        return `“${target}” could not be filled in within ${duration}`;
      }
    }
  }
  if (!message) return title;
  const number = message.match(
    /^could not convert string to float: (['"])(.*)\1$/,
  )?.[2];
  if (number && !isMaskedValue(number)) return `“${number}” is not a number`;
  const integer = message.match(
    /^invalid literal for int\(\) with base 10: (['"])(.*)\1$/,
  )?.[2];
  if (integer && !isMaskedValue(integer))
    return `“${integer}” is not a whole number`;
  const key =
    exceptionClass === "KeyError" && message.match(/^(['"])(.+)\1$/)?.[2];
  if (key && !isMaskedValue(key)) return `“${key}” is missing in the data`;
  if (message === "list index out of range")
    return "The list has fewer entries than the code expects";
  if (message.startsWith("'NoneType' object "))
    return "A value that the code needs is empty";
  if (message === "division by zero") return "The code divided by zero";
  return title;
}
