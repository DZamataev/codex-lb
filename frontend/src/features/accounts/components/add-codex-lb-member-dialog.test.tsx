import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { AddCodexLbMemberDialog } from "@/features/accounts/components/add-codex-lb-member-dialog";

describe("AddCodexLbMemberDialog", () => {
  it("adds a member with the preserve routing policy by default", async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn().mockResolvedValue(undefined);
    const onOpenChange = vi.fn();
    render(
      <AddCodexLbMemberDialog
        open
        busy={false}
        error={null}
        onOpenChange={onOpenChange}
        onCreate={onCreate}
        onUpdate={vi.fn()}
      />,
    );

    const submit = screen.getByRole("button", { name: "Add" });
    expect(submit).toBeDisabled();
    expect(screen.getByLabelText("API key")).toHaveAttribute("type", "password");
    expect(screen.getByRole("combobox", { name: "Routing policy" })).toHaveTextContent("Preserve");

    await user.type(screen.getByLabelText("Name"), "clb");
    await user.type(screen.getByLabelText("Base URL"), "https://clb.example.com/backend-api/codex");
    await user.type(screen.getByLabelText("API key"), "sk-secret");
    await user.click(submit);

    expect(onCreate).toHaveBeenCalledWith({
      alias: "clb",
      baseUrl: "https://clb.example.com/backend-api/codex",
      apiKey: "sk-secret",
      routingPolicy: "preserve",
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("edits a member without allowing a base URL change", async () => {
    const user = userEvent.setup();
    const onUpdate = vi.fn().mockResolvedValue(undefined);
    render(
      <AddCodexLbMemberDialog
        open
        busy={false}
        error={null}
        member={{ accountId: "codex_lb_1", alias: "clb", upstreamBaseUrl: "https://clb.example.com" }}
        onOpenChange={vi.fn()}
        onCreate={vi.fn()}
        onUpdate={onUpdate}
      />,
    );

    const baseUrl = screen.getByLabelText("Base URL");
    expect(baseUrl).toHaveValue("https://clb.example.com");
    expect(baseUrl).toBeDisabled();
    expect(screen.queryByRole("combobox", { name: "Routing policy" })).not.toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    await user.type(screen.getByLabelText(/New API key/), "sk-rotated");
    await user.click(save);

    expect(onUpdate).toHaveBeenCalledWith("codex_lb_1", { alias: undefined, apiKey: "sk-rotated" });
  });

  it("keeps the form open and shows the error when saving fails", async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    const { rerender } = render(
      <AddCodexLbMemberDialog
        open
        busy={false}
        error={null}
        onOpenChange={onOpenChange}
        onCreate={vi.fn().mockRejectedValue(new Error("invalid"))}
        onUpdate={vi.fn()}
      />,
    );
    await user.type(screen.getByLabelText("Name"), "clb");
    await user.type(screen.getByLabelText("Base URL"), "http://clb.example.com");
    await user.type(screen.getByLabelText("API key"), "sk-secret");
    await user.click(screen.getByRole("button", { name: "Add" }));
    rerender(
      <AddCodexLbMemberDialog
        open
        busy={false}
        error="Base URL must use https"
        onOpenChange={onOpenChange}
        onCreate={vi.fn()}
        onUpdate={vi.fn()}
      />,
    );

    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByText("Base URL must use https")).toBeInTheDocument();
  });
});
