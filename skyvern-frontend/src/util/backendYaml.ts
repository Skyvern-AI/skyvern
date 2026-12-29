import { stringify, type ScalarTag } from "yaml";

// PyYAML also gives a plain `=` a type of its own and refuses a plain text with a tab in it.
const PYYAML_TEXT: ScalarTag = {
  tag: "tag:yaml.org,2002:value",
  default: true,
  test: /^=$|\t/,
  resolve: (text) => text,
};

// PyYAML reads `1e-7` as a text: a number with an exponent needs a dot.
const PYYAML_EXPONENT: ScalarTag = {
  tag: "tag:yaml.org,2002:float",
  default: true,
  identify: (value) =>
    typeof value === "number" && /^-?\d+e/.test(String(value)),
  test: /^-?\d+\.0e[-+]\d+$/,
  resolve: Number,
  stringify: ({ value }) => String(value).replace("e", ".0e"),
};

// The backend parses with PyYAML (YAML 1.1), which reads plain `yes`, `on`, `1:30` or `1_000` as a bool or an
// int; `compat` quotes those strings.
export function toBackendYaml(value: unknown): string {
  return stringify(value, {
    compat: "yaml-1.1",
    // The first tag that identifies a value writes it.
    customTags: (tags) => [PYYAML_EXPONENT, ...tags, PYYAML_TEXT],
  });
}
