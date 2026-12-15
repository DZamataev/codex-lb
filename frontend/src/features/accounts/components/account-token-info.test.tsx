import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { AccountTokenInfo } from "@/features/accounts/components/account-token-info";
import { createAccountSummary } from "@/test/mocks/factories";

describe("AccountTokenInfo", () => {
  it("shows token status for a ChatGPT account", () => {
    render(<AccountTokenInfo account={createAccountSummary()} />);
    expect(screen.getByText("Token Status")).toBeInTheDocument();
  });

  it("renders nothing for a codex-lb member", () => {
    const { container } = render(<AccountTokenInfo account={createAccountSummary({ kind: "codex_lb", auth: null })} />);
    expect(container).toBeEmptyDOMElement();
  });
});
