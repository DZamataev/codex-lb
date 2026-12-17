import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AccountUsagePanel } from "@/features/accounts/components/account-usage-panel";
import { AccountSummarySchema } from "@/features/accounts/schemas";
import { useDateDisplayFormatStore } from "@/hooks/use-date-format";
import { createAccountSummary, createAccountTrends } from "@/test/mocks/factories";
import { formatDateTimeInline } from "@/utils/formatters";

describe("AccountUsagePanel", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00.000Z"));
    useDateDisplayFormatStore.setState({ dateDisplayFormat: "iso8601" });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows '--' for missing quota percent instead of 0%", () => {
    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: null,
        secondaryRemainingPercent: 67,
      },
      windowMinutesPrimary: 300,
      windowMinutesSecondary: 10_080,
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.getByText("5h remaining")).toBeInTheDocument();
    expect(screen.getByText("--")).toBeInTheDocument();
  });

  it("hides 5h row for weekly-only accounts", () => {
    const account = createAccountSummary({
      planType: "free",
      usage: {
        primaryRemainingPercent: null,
        secondaryRemainingPercent: 76,
      },
      windowMinutesPrimary: null,
      windowMinutesSecondary: 10_080,
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.queryByText("5h remaining")).not.toBeInTheDocument();
    expect(screen.getByText("Weekly remaining")).toBeInTheDocument();
  });

  it("shows only Monthly for monthly-only free accounts", () => {
    const account = createAccountSummary({
      planType: "free",
      usage: {
        primaryRemainingPercent: null,
        secondaryRemainingPercent: null,
        monthlyRemainingPercent: 95,
      },
      windowMinutesPrimary: null,
      windowMinutesSecondary: null,
      windowMinutesMonthly: 43_200,
      resetAtPrimary: null,
      resetAtSecondary: null,
      resetAtMonthly: "2026-01-31T00:00:00.000Z",
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.getByText("Monthly remaining")).toBeInTheDocument();
    expect(screen.queryByText("5h remaining")).not.toBeInTheDocument();
    expect(screen.queryByText("Weekly remaining")).not.toBeInTheDocument();
  });

  it("renders mapped label for the known gated additional quota limit", () => {
    const account = createAccountSummary({
      additionalQuotas: [
        {
          limitName: "codex_spark",
          meteredFeature: "codex_bengalfox",
          routingPolicy: "inherit",
          primaryWindow: {
            usedPercent: 35,
            resetAt: Math.floor(new Date("2026-01-07T13:00:00.000Z").getTime() / 1000),
            windowMinutes: 300,
          },
          secondaryWindow: null,
        },
      ],
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.getByText("Additional Quotas")).toBeInTheDocument();
    expect(screen.getByText("GPT-5.3-Codex-Spark")).toBeInTheDocument();
    expect(screen.getByText(/35% used/)).toBeInTheDocument();
    expect(screen.getByText("Resets in 6d 13h")).toBeInTheDocument();
  });

  it("renders request log usage summary when available", () => {
    const account = createAccountSummary({
      requestUsage: {
        requestCount: 7,
        totalTokens: 51_480,
        cachedInputTokens: 41_470,
        totalCostUsd: 0.13,
      },
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    expect(screen.getByText("Request logs total")).toBeInTheDocument();
    expect(screen.getByText(/\$0\.13/)).toBeInTheDocument();
    expect(screen.getByText(/51\.48K tok/)).toBeInTheDocument();
  });

  it("renders usage reset credit availability when provided", () => {
    const account = createAccountSummary();

    render(
      <AccountUsagePanel
        account={account}
        trends={null}
        resetCredits={{ availableCount: 3 }}
      />,
    );

    expect(screen.getByText("Usage resets")).toBeInTheDocument();
    expect(screen.getByText("3 available")).toBeInTheDocument();
  });

  it("shows the nearest reset-credit expiry when provided", () => {
    const expiresAt = "2026-01-01T02:34:56.000Z";
    const isoExpiry = formatDateTimeInline(expiresAt, "iso8601");
    const account = createAccountSummary({
      resetCreditNearestExpiresAt: expiresAt,
    });

    render(
      <AccountUsagePanel
        account={account}
        trends={null}
        resetCredits={{ availableCount: 3 }}
      />,
    );

    expect(
      screen.getByText((_, element) => {
        const text = element?.textContent ?? "";
        return text.startsWith("Expires ") && text.includes("(2h)") && !text.includes("available");
      }),
    ).toBeInTheDocument();
    const row = screen.getByText("Usage resets").closest("div");
    const rowText = row?.textContent ?? "";
    expect(rowText.indexOf("Expires ")).toBeGreaterThan(-1);
    expect(rowText.indexOf("Expires ")).toBeLessThan(rowText.indexOf("3 available"));
    expect(rowText).toContain(isoExpiry);

    act(() => {
      useDateDisplayFormatStore.setState({ dateDisplayFormat: "default" });
    });

    expect(row?.textContent).toContain(formatDateTimeInline(expiresAt, "default"));
    expect(row?.textContent).not.toContain(isoExpiry);
  });

  it("renders a usage reset action when provided", () => {
    const account = createAccountSummary({ accountId: "acc_reset" });
    const onReset = vi.fn();

    render(
      <AccountUsagePanel
        account={account}
        trends={null}
        resetCredits={{ availableCount: 1 }}
        onReset={onReset}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Reset usage" }));

    expect(onReset).toHaveBeenCalledWith("acc_reset");
    expect(onReset).toHaveBeenCalledTimes(1);
  });

  it("shows the weekly plan legend when scheduled trend data exists", () => {
    const account = createAccountSummary();
    const trends = createAccountTrends(account.accountId, {
      secondaryScheduled: [
        { t: "2026-01-01T00:00:00.000Z", v: 100 },
        { t: "2026-01-01T01:00:00.000Z", v: 99.4 },
      ],
    });

    render(<AccountUsagePanel account={account} trends={trends} />);

    expect(screen.getByText("Weekly plan")).toBeInTheDocument();
  });

  it("shows trends when only secondary scheduled trend points are present", () => {
    const account = createAccountSummary();
    const trends = createAccountTrends(account.accountId, {
      primary: [],
      secondary: [],
      secondaryScheduled: [
        { t: "2026-01-01T00:00:00.000Z", v: 100 },
        { t: "2026-01-01T06:00:00.000Z", v: 92 },
      ],
    });

    render(<AccountUsagePanel account={account} trends={trends} />);

    expect(screen.getByText("7-day trend")).toBeInTheDocument();
    expect(screen.getByText("Weekly plan")).toBeInTheDocument();
  });
  it("omits the 5h legend for a monthly-only trend", () => {
    const account = createAccountSummary({
      windowMinutesPrimary: null, windowMinutesSecondary: null, windowMinutesMonthly: 43200,
      usage: { primaryRemainingPercent: null, secondaryRemainingPercent: null, monthlyRemainingPercent: 85 },
    });
    render(<AccountUsagePanel account={account} trends={createAccountTrends(account.accountId, {
      primary: [], secondary: [{ t: "2026-01-01T00:00:00Z", v: 85 }], secondaryScheduled: [],
    })} />);
    expect(screen.queryByText("5h")).not.toBeInTheDocument();
    expect(screen.getByText("Monthly")).toBeInTheDocument();
  });

  it("resets smoothed quota values when switching from dual-window to monthly-only accounts", () => {
    const { rerender } = render(<AccountUsagePanel account={createAccountSummary()} />);
    expect(screen.getByText("5h remaining")).toBeInTheDocument();
    rerender(<AccountUsagePanel account={createAccountSummary({
      accountId: "monthly-account", windowMinutesPrimary: null, windowMinutesSecondary: null,
      windowMinutesMonthly: 43200,
      usage: { primaryRemainingPercent: null, secondaryRemainingPercent: null, monthlyRemainingPercent: 85 },
    })} />);
    expect(screen.queryByText("5h remaining")).not.toBeInTheDocument();
    expect(screen.queryByText("Weekly remaining")).not.toBeInTheDocument();
    expect(screen.getByText("Monthly remaining")).toBeInTheDocument();
    expect(screen.getByText("85%")).toBeInTheDocument();
  });

  it("shows a member's origin, reported capacity, stale usage and hold state", () => {
    const account = createAccountSummary({
      accountId: "codex_lb_1",
      kind: "codex_lb",
      planType: "codex_lb",
      upstreamBaseUrl: "https://clb.example.com",
      usage: { primaryRemainingPercent: null, secondaryRemainingPercent: 83 },
      windowMinutesPrimary: null,
      capacityCreditsPrimary: null,
      capacityCreditsSecondary: 37_800,
      memberUsageStaleSince: "2025-12-31T23:40:00.000Z",
      memberHold: { reason: "auth", level: 2, until: "2025-12-31T23:59:00.000Z", awaitingCheck: true },
    });

    render(<AccountUsagePanel account={account} trends={null} />);

    const info = screen.getByTestId("codex-lb-member-info");
    expect(info).toHaveTextContent("https://clb.example.com");
    expect(info).toHaveTextContent("Weekly 37.8K");
    expect(info).toHaveTextContent(`Usage stale since ${formatDateTimeInline("2025-12-31T23:40:00.000Z")}`);
    expect(info).toHaveTextContent("API key rejected (level 2) · awaiting check");
    // A member always shows both windows; the unreported one reads "--".
    expect(screen.getByText("5h remaining")).toBeInTheDocument();
    expect(screen.getByText("--")).toBeInTheDocument();
  });

  it.each([
    ["missing", "Model list unavailable"],
    ["stale", "Model list out of date"],
    ["empty", "Model list empty"],
  ])("shows this worker's %s catalog and the hold together", (state, label) => {
    const at = "2025-12-31T23:59:00.000Z";
    const account = AccountSummarySchema.parse({
      ...createAccountSummary({ kind: "codex_lb", planType: "codex_lb" }),
      catalog: {
        state, fetchedAt: state === "missing" ? null : "2025-12-31T20:00:00Z", modelCount: 0,
        lastError: { status: 429, kind: "key_limit", at },
      },
      memberHold: { reason: "key_limit", level: 0, until: "2026-01-03T00:00:00Z", awaitingCheck: false },
    });
    render(<AccountUsagePanel account={account} trends={null} />);
    const info = screen.getByTestId("codex-lb-member-info");
    expect(info).toHaveTextContent(label);
    expect(info).toHaveTextContent("This worker");
    expect(info).toHaveTextContent("won’t select this member for new requests");
    expect(info).toHaveTextContent(`429 key limit at ${formatDateTimeInline(at)}`);
    expect(info).toHaveTextContent("Key limit reached");
  });

  it("omits the status of a network error without a stray space", () => {
    const at = "2025-12-31T23:59:00.000Z";
    const account = AccountSummarySchema.parse({
      ...createAccountSummary({ kind: "codex_lb", planType: "codex_lb" }),
      catalog: { state: "missing", fetchedAt: null, modelCount: 0, lastError: { status: 0, kind: "network", at } },
    });
    render(<AccountUsagePanel account={account} trends={null} />);
    expect(screen.getByTestId("codex-lb-member-info").textContent).toContain(
      `Last check network error at ${formatDateTimeInline(at)}`,
    );
  });

  it("keeps a still usable model list quiet after a refresh error", () => {
    const account = AccountSummarySchema.parse({
      ...createAccountSummary({ kind: "codex_lb", planType: "codex_lb" }),
      catalog: {
        state: "ok", fetchedAt: "2025-12-31T23:55:00Z", modelCount: 1,
        lastError: { status: 503, kind: "server", at: "2025-12-31T23:59:00Z" },
      },
    });
    render(<AccountUsagePanel account={account} trends={null} />);
    expect(screen.getByTestId("codex-lb-member-info")).not.toHaveTextContent("This worker");
  });

  it("does not show member details for a ChatGPT account", () => {
    render(<AccountUsagePanel account={createAccountSummary()} trends={null} />);
    expect(screen.queryByTestId("codex-lb-member-info")).not.toBeInTheDocument();
  });
});
