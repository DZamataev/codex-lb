import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AccountActions } from "@/features/accounts/components/account-actions";
import { isAutoPreserved } from "@/features/accounts/auto-preserve";
import { AutoPreserveNotice, AutoPreserveToggle } from "@/features/accounts/components/account-auto-preserve";
import { AccountListItem } from "@/features/accounts/components/account-list-item";
import { createAccountSummary } from "@/test/mocks/factories";

const NOW = Date.parse("2026-12-17T12:00:00.000Z");

const AUTO_PRESERVED = {
  routingPolicy: "preserve" as const,
  autoPreserveEnabled: true,
  autoPreserve: {
    preservedAt: "2026-12-17T10:00:00.000Z",
    previousPolicy: "normal" as const,
    faultCount: 34,
    attemptCount: 210,
    topCodes: ["server_is_overloaded", "server_error"],
  },
};

function renderActions(overrides: Parameters<typeof createAccountSummary>[0], onAutoPreserveChange?: () => void) {
  return render(
    <AccountActions
      account={createAccountSummary(overrides)}
      busy={false}
      onPause={vi.fn()}
      onResume={vi.fn()}
      onProbe={vi.fn()}
      onDelete={vi.fn()}
      onReauth={vi.fn()}
      onExportAuth={vi.fn()}
      onResetCredit={vi.fn()}
      onSecurityWorkAuthorizedChange={vi.fn()}
      onLimitWarmupChange={vi.fn()}
      onRoutingPolicyChange={vi.fn()}
      onAutoPreserveChange={onAutoPreserveChange}
    />,
  );
}

describe("AutoPreserveNotice", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows when, the fault counts, the rate, the top code and the previous policy", () => {
    render(<AutoPreserveNotice account={createAccountSummary(AUTO_PRESERVED)} />);

    const notice = screen.getByTestId("account-auto-preserve-notice");
    expect(notice).toHaveTextContent(
      "Auto-preserved 2 hours ago: 34/210 faults (16.2%) in 24h, mostly server_is_overloaded — was Normal",
    );
    expect(notice).toHaveTextContent("only errors after that count");
  });

  it("falls back to the code-less text and names burn-first", () => {
    render(
      <AutoPreserveNotice
        account={createAccountSummary({
          ...AUTO_PRESERVED,
          autoPreserve: { ...AUTO_PRESERVED.autoPreserve, previousPolicy: "burn_first", topCodes: [] },
        })}
      />,
    );

    expect(screen.getByTestId("account-auto-preserve-notice")).toHaveTextContent(
      "Auto-preserved 2 hours ago: 34/210 faults (16.2%) in 24h — was Burn first",
    );
  });

  it("stays hidden without a marker or once the policy is no longer preserve", () => {
    const { rerender } = render(<AutoPreserveNotice account={createAccountSummary({ routingPolicy: "preserve" })} />);
    expect(screen.queryByTestId("account-auto-preserve-notice")).toBeNull();

    rerender(<AutoPreserveNotice account={createAccountSummary({ ...AUTO_PRESERVED, routingPolicy: "normal" })} />);
    expect(screen.queryByTestId("account-auto-preserve-notice")).toBeNull();
    expect(isAutoPreserved(createAccountSummary({ ...AUTO_PRESERVED, routingPolicy: "normal" }))).toBe(false);
  });
});

describe("AutoPreserveToggle", () => {
  it("reflects the flag and reports the new value", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <AutoPreserveToggle
        account={createAccountSummary({ autoPreserveEnabled: false })}
        disabled={false}
        onChange={onChange}
      />,
    );

    const toggle = screen.getByRole("switch", { name: "Auto-preserve on errors" });
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    expect(onChange).toHaveBeenCalledWith("acc_primary", true);
  });

  it("is disabled while busy or read-only", () => {
    render(
      <AutoPreserveToggle account={createAccountSummary({ autoPreserveEnabled: true })} disabled onChange={vi.fn()} />,
    );

    const toggle = screen.getByRole("switch", { name: "Auto-preserve on errors" });
    expect(toggle).toBeChecked();
    expect(toggle).toBeDisabled();
  });
});

describe("AccountActions auto-preserve", () => {
  it("renders the notice and the toggle next to the routing policy", async () => {
    const user = userEvent.setup();
    const onAutoPreserveChange = vi.fn();
    renderActions(AUTO_PRESERVED, onAutoPreserveChange);

    expect(screen.getByRole("combobox", { name: "Routing policy" })).toBeInTheDocument();
    expect(screen.getByTestId("account-auto-preserve-notice")).toBeInTheDocument();
    await user.click(screen.getByRole("switch", { name: "Auto-preserve on errors" }));
    expect(onAutoPreserveChange).toHaveBeenCalledWith("acc_primary", false);
  });

  it("omits the toggle when no handler is wired", () => {
    renderActions({ routingPolicy: "normal" });

    expect(screen.queryByRole("switch", { name: "Auto-preserve on errors" })).toBeNull();
    expect(screen.queryByTestId("account-auto-preserve-notice")).toBeNull();
  });
});

describe("AccountListItem auto indicator", () => {
  it("marks an automatic preserve on the policy badge only", () => {
    const { rerender } = render(
      <AccountListItem account={createAccountSummary(AUTO_PRESERVED)} selected={false} onSelect={vi.fn()} />,
    );
    expect(screen.getByTestId("routing-policy-auto")).toHaveTextContent("auto");

    rerender(
      <AccountListItem
        account={createAccountSummary({ routingPolicy: "preserve", autoPreserve: null })}
        selected={false}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("routing-policy-auto")).toBeNull();
  });
});
