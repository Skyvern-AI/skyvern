// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  createEvent,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { useState, type ComponentProps } from "react";
import { ReactFlowProvider } from "@xyflow/react";
import { afterEach, describe, expect, test } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { FeatureFlagContext } from "@/hooks/useFeatureFlag";
import { PageSlotsProvider } from "@/store/PageSlots";
import { useWorkflowParametersStore } from "@/store/WorkflowParametersStore";
import { WorkflowPermanentIdContext } from "@/routes/workflows/WorkflowPermanentIdContext";
import { WorkflowBlockParameterSelect } from "@/routes/workflows/editor/nodes/WorkflowBlockParameterSelect";

import { WorkflowScopeContext } from "@/routes/workflows/editor/WorkflowScopeContext";

import { WorkflowBlockInput } from "./WorkflowBlockInput";
import { WorkflowBlockInputSet } from "./WorkflowBlockInputSet";

afterEach(cleanup);

function renderInput(
  readOnly: boolean,
  enabled = false,
  props: Partial<ComponentProps<typeof WorkflowBlockInput>> = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <FeatureFlagContext.Provider value={() => enabled}>
        <ReactFlowProvider>
          <WorkflowScopeContext.Provider value={{ workflowId: "w", readOnly }}>
            <WorkflowBlockInput
              nodeId="n1"
              value="suffix.csv"
              onChange={() => {}}
              {...props}
            />
          </WorkflowScopeContext.Provider>
        </ReactFlowProvider>
      </FeatureFlagContext.Provider>
    </QueryClientProvider>,
  );
}

describe("WorkflowBlockInput in a read-only scope", () => {
  test("stays editable with the parameter action in the live editor scope", () => {
    const view = renderInput(false);
    const input = screen.getByRole("textbox") as HTMLInputElement;
    expect(input.readOnly).toBe(false);
    expect(screen.queryByTestId("block-input-actions")).not.toBeNull();
    view.unmount();

    useWorkflowParametersStore.setState({
      parameters: [
        {
          key: "email",
          parameterType: "workflow",
          dataType: "json",
          defaultValue: null,
        },
      ],
    });
    const selectedKeys: string[] = [];
    const emptyKeys = new Set<string>();
    function Picker({ useSet }: { useSet: boolean }) {
      const [selected, setSelected] = useState("");
      return (
        <>
          {useSet ? (
            <WorkflowBlockInputSet
              nodeId="n1"
              values={emptyKeys}
              onChange={(keys) => selectedKeys.push([...keys].join(","))}
            />
          ) : (
            <>
              <WorkflowBlockParameterSelect nodeId="n1" onAdd={setSelected} />
              <WorkflowBlockInput
                nodeId="n1"
                value="{{ email.subject }}"
                onChange={() => {}}
              />
              <WorkflowBlockInput
                nodeId="n1"
                value="{{ folder_output.id }}"
                onChange={() => {}}
              />
            </>
          )}
          <output>{selected}</output>
        </>
      );
    }
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client.setQueryData(
      ["integrationCatalog"],
      [
        {
          id: "drive",
          name: "Drive",
          status: "live",
          actions: [
            {
              id: "create",
              name: "Create",
              description: "",
              inputs: {},
              outputs: {
                properties: { id: { type: "string", title: "Folder ID" } },
              },
            },
            {
              id: "upload",
              name: "Upload",
              description: "",
              inputs: {},
              outputs: {
                type: "array",
                title: "Uploaded file links",
                items: { type: "string" },
              },
            },
          ],
        },
      ],
    );
    const picker = (enabled: boolean, useSet = false) => (
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ReactFlowProvider
            initialNodes={[
              {
                id: "upload",
                type: "integrationAction",
                position: { x: 0, y: -1 },
                data: {
                  label: "upload",
                  integrationId: "drive",
                  actionId: "upload",
                },
              },
              {
                id: "upstream",
                type: "integrationAction",
                position: { x: 0, y: 0 },
                data: {
                  label: "folder",
                  integrationId: "drive",
                  actionId: "create",
                },
              },
              {
                id: "n1",
                type: "task",
                position: { x: 0, y: 1 },
                data: { label: "task" },
              },
              {
                id: "later",
                type: "integrationAction",
                position: { x: 0, y: 2 },
                data: {
                  label: "later",
                  integrationId: "drive",
                  actionId: "create",
                },
              },
            ]}
            initialEdges={[
              { id: "e0", source: "upload", target: "upstream" },
              { id: "e1", source: "upstream", target: "n1" },
              { id: "e2", source: "n1", target: "later" },
            ]}
          >
            <FeatureFlagContext.Provider value={() => enabled}>
              <WorkflowPermanentIdContext.Provider value="w">
                <PageSlotsProvider
                  value={{
                    workflowInputFields: ({ children }) =>
                      children([
                        {
                          inputKey: "email",
                          fields: [
                            {
                              path: "subject",
                              label: "Email subject",
                              example: "Invoice",
                            },
                          ],
                        },
                      ]),
                  }}
                >
                  <Picker useSet={useSet} />
                </PageSlotsProvider>
              </WorkflowPermanentIdContext.Provider>
            </FeatureFlagContext.Provider>
          </ReactFlowProvider>
        </QueryClientProvider>
      </MemoryRouter>
    );
    const rendered = render(picker(false));
    expect(screen.getByText("email")).toBeTruthy();
    expect(screen.queryByText("Email subject")).toBeNull();
    rendered.rerender(picker(true));
    expect(
      screen.getByText("email › Email subject").parentElement?.title,
    ).toContain("Invoice");
    expect(screen.getByText("folder › Folder ID")).toBeTruthy();
    fireEvent.click(screen.getByText("Email subject").closest("button")!);
    expect(screen.getByText("email.subject")).toBeTruthy();
    fireEvent.click(screen.getByText("Block Outputs"));
    fireEvent.click(screen.getByRole("button", { name: "Folder ID" }));
    expect(screen.getByText("folder_output.id")).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: "Uploaded file links" }),
    );
    expect(screen.getByText("upload_output")).toBeTruthy();
    expect(screen.queryByText(/later ·/)).toBeNull();
    rendered.unmount();

    render(picker(true, true));
    fireEvent.click(screen.getByTestId("input-set-add").firstElementChild!);
    expect(screen.queryByText("Email subject")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "email" }));
    expect(selectedKeys).toContain("email");
    fireEvent.click(screen.getByText("Block Outputs"));
    expect(screen.queryByText("Folder ID")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "folder_output" }));
    expect(selectedKeys).toContain("folder_output");
    fireEvent.click(screen.getByText("System"));
    expect(screen.getByText("No system values")).toBeTruthy();
    cleanup();
    const label = document.createElement("label");
    label.htmlFor = "message-id";
    label.textContent = "Message ID";
    document.body.appendChild(label);
    const hint = document.createElement("span");
    hint.id = "message-hint";
    hint.textContent = "Enter a message ID";
    document.body.appendChild(hint);
    renderInput(false, true, {
      id: "message-id",
      name: "messageId",
      required: true,
      "aria-describedby": "message-hint",
      ...{ "data-testid": "mapped-message" },
      value: "{{ order_output.id }}",
    });
    const labeledChip = screen.getByLabelText("Message ID");
    expect(labeledChip.getAttribute("name")).toBe("messageId");
    expect(labeledChip.getAttribute("aria-required")).toBeNull();
    expect(
      screen.getByRole("button", {
        name: "Message ID",
        description: "Enter a message ID order › id Required",
      }),
    ).toBe(labeledChip);
    expect(labeledChip.getAttribute("data-testid")).toBe("mapped-message");
    fireEvent.click(label);
    expect(screen.getByRole("textbox")).toBeTruthy();
    label.remove();
    hint.remove();
    cleanup();
    renderInput(false, true, { value: "{{ order_output.id }}" });
    expect(
      screen.getByRole("button", { description: "order › id" }),
    ).toBeTruthy();
    fireEvent.click(screen.getByTitle("Edit as text"));
    const pickerButton = screen.getByRole("button", { name: "Use a value" });
    const mouseDown = createEvent.mouseDown(pickerButton);
    fireEvent(pickerButton, mouseDown);
    expect(mouseDown.defaultPrevented).toBe(true);
    fireEvent.blur(screen.getByRole("textbox"), {
      relatedTarget: pickerButton,
    });
    fireEvent.click(pickerButton);
    fireEvent.blur(screen.getByRole("textbox"), { relatedTarget: null });
    expect(screen.getByText("Add Input")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "email" }));
    expect((screen.getByRole("textbox") as HTMLInputElement).value).toBe(
      "{{ order_output.id }}{{email}}",
    );
    useWorkflowParametersStore.setState({ parameters: [] });
    cleanup();
    renderInput(false, true, {
      value: "{{ order_output.id }}",
      className: "w-52",
    });
    expect(screen.getByText("order › id")).toBeTruthy();
    expect(
      screen
        .getByTitle("Edit as text")
        .parentElement?.classList.contains("w-52"),
    ).toBe(true);
    expect(
      screen
        .getByTitle("Edit as text")
        .parentElement?.classList.contains("w-full"),
    ).toBe(false);
    fireEvent.click(screen.getByTitle("Edit as text"));
    expect((screen.getByRole("textbox") as HTMLInputElement).value).toBe(
      "{{ order_output.id }}",
    );
    fireEvent.blur(screen.getByRole("textbox"));
    fireEvent.click(screen.getByRole("button", { name: "Remove this value" }));
    expect(screen.getByText("Use a value")).toBeTruthy();
    cleanup();
    renderInput(false, true, { value: "Result {{ order_output.id }}" });
    expect(screen.getByText("Uses")).toBeTruthy();
    expect((screen.getByRole("textbox") as HTMLInputElement).value).toBe(
      "Result {{ order_output.id }}",
    );
    cleanup();
    renderInput(false, false, { value: "{{ order_output.id }}" });
    expect((screen.getByRole("textbox") as HTMLInputElement).value).toBe(
      "{{ order_output.id }}",
    );
    expect(screen.queryByText("Uses")).toBeNull();
  });

  // Comparison canvases need the value readable (still in the a11y tree) but not editable.
  test("is readOnly and hides actions in a read-only comparison scope", () => {
    renderInput(true);
    const input = screen.getByRole("textbox") as HTMLInputElement;
    expect(input.readOnly).toBe(true);
    expect(screen.queryByTestId("block-input-actions")).toBeNull();
    cleanup();
    renderInput(true, true, { value: "{{ source_output.id }}" });
    expect(
      screen.queryByRole("button", { name: "Remove this value" }),
    ).toBeNull();
    fireEvent.click(screen.getByTitle("Edit as text"));
    expect((screen.getByRole("textbox") as HTMLInputElement).readOnly).toBe(
      true,
    );
  });
});
