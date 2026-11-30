import { describe, expect, it } from "vitest";

import type { WorkflowApiResponse } from "../types/workflowTypes";
import { convertForExport } from "./useWorkflowRowActions";

const workflow = {
  title: "Agent",
  workflow_definition: { version: 2, blocks: [], parameters: [] },
  extra_http_headers: { "x-api-key": "***", "x-route": "{{ route }}" },
  cdp_connect_headers: { authorization: "***" },
} as unknown as WorkflowApiResponse;

describe("convertForExport", () => {
  it("exports hidden header values as blank and names them", () => {
    const { request, blankedHeaderNames } = convertForExport(workflow);
    expect(request.title).toBe("Agent");
    expect(request.extra_http_headers).toEqual({
      "x-api-key": "",
      "x-route": "{{ route }}",
    });
    expect(request.cdp_connect_headers).toEqual({ authorization: "" });
    expect(blankedHeaderNames).toEqual(["x-api-key", "authorization"]);
  });
});
