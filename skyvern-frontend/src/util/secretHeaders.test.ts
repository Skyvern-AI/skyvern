import { describe, expect, it } from "vitest";

import { blankMaskedHeaderValues, parseHeaderJson } from "./secretHeaders";

describe("parseHeaderJson", () => {
  it("parses object headers and stringifies values", () => {
    expect(parseHeaderJson('{"x-api-key":"secret","x-count":3}')).toEqual({
      "x-api-key": "secret",
      "x-count": "3",
    });
  });

  it("rejects array headers", () => {
    expect(() => parseHeaderJson('["x-api-key"]')).toThrow(
      "Headers must be a JSON object",
    );
  });

  it("rejects null headers", () => {
    expect(() => parseHeaderJson("null")).toThrow(
      "Headers must be a JSON object",
    );
  });
});

describe("blankMaskedHeaderValues", () => {
  it("blanks masked values, keeps names, templates, literals and kept masks", () => {
    expect(
      blankMaskedHeaderValues(
        {
          "x-api-key": "***",
          "x-org": "***",
          "x-route": "{{ route }}",
          "x-plain": "visible",
        },
        (name) => name === "x-org",
      ),
    ).toEqual({
      headers: {
        "x-api-key": "",
        "x-org": "***",
        "x-route": "{{ route }}",
        "x-plain": "visible",
      },
      blankedNames: ["x-api-key"],
    });
    expect(blankMaskedHeaderValues(null)).toEqual({
      headers: null,
      blankedNames: [],
    });
  });
});
