import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { MemoryRouter } from "react-router-dom";

import {
  AccountErrorChip,
  AccountErrorSummaryPanel,
} from "@/features/accounts/components/account-error-summary";
import {
  ACCOUNT_ERROR_SUMMARY_QUERY_KEY,
  shouldShowAccountErrorChip,
  type AccountErrorSummary,
  type AccountErrorSummaryResponse,
} from "@/features/accounts/error-summary-api";
import { useAuthStore } from "@/features/auth/hooks/use-auth";
import { ADMIN_PERMISSIONS } from "@/test/mocks/factories";
import { server } from "@/test/mocks/server";

function renderWithClient(ui: ReactElement, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <MemoryRouter>{ui}</MemoryRouter>
      </QueryClientProvider>,
    ),
  };
}

function makeSummary(overrides: Partial<AccountErrorSummary> = {}): AccountErrorSummary {
  return {
    accountId: "acc_sw1",
    kind: "chatgpt",
    requestCount: 1303,
    errorCount: 243,
    cancelledCount: 4,
    errorRate: 243 / 1303,
    lastErrorAt: "2026-12-15T10:20:30Z",
    lastErrorCode: "server_is_overloaded",
    classes: [
      { class: "overloaded", count: 174, topCodes: ["server_is_overloaded"] },
      {
        class: "auth",
        count: 48,
        topCodes: ["invalid_api_key", "member_auth_rejected", "token_expired"],
      },
    ],
    ...overrides,
  };
}

function makeResponse(overrides: Partial<AccountErrorSummaryResponse> = {}): AccountErrorSummaryResponse {
  return {
    accounts: [makeSummary()],
    fleetErrorRate: 0.05,
    fleetErrorCount: 130,
    fleetRequestCount: 2600,
    generatedAt: "2026-12-15T12:00:00Z",
    ...overrides,
  };
}

const DEFAULT_FLEET = { fleetErrorCount: 20, fleetRequestCount: 1000 };

describe("shouldShowAccountErrorChip", () => {
  beforeEach(() => {
    useAuthStore.setState({ permissions: ADMIN_PERMISSIONS });
  });

  afterEach(() => {
    useAuthStore.setState({ permissions: [] });
  });

  it("requires at least 20 errors even at a high rate", () => {
    const below = makeSummary({ requestCount: 20, errorCount: 19, errorRate: 0.95 });
    const at = makeSummary({ requestCount: 20, errorCount: 20, errorRate: 1 });
    expect(shouldShowAccountErrorChip(below, DEFAULT_FLEET)).toBe(false);
    expect(shouldShowAccountErrorChip(at, DEFAULT_FLEET)).toBe(true);
  });

  it("treats exactly 10% as meeting the rate floor and 20/201 as below it", () => {
    const exact = makeSummary({ requestCount: 200, errorCount: 20, errorRate: 0.1 });
    const below = makeSummary({ requestCount: 201, errorCount: 20, errorRate: 20 / 201 });
    const fleet = { fleetErrorCount: 20, fleetRequestCount: 200 };
    expect(shouldShowAccountErrorChip(exact, fleet)).toBe(true);
    expect(shouldShowAccountErrorChip(below, fleet)).toBe(false);
  });

  it("treats exactly 3x the fleet numerator/denominator as inclusive and just below as hidden", () => {
    const fleet = { fleetErrorCount: 20, fleetRequestCount: 1000 };
    const exact = makeSummary({ requestCount: 1000, errorCount: 60, errorRate: 0.06 });
    const below = makeSummary({ requestCount: 1000, errorCount: 59, errorRate: 0.059 });
    expect(shouldShowAccountErrorChip(exact, fleet)).toBe(true);
    expect(shouldShowAccountErrorChip(below, fleet)).toBe(false);
  });

  it("does not divide by zero or fire on an empty fleet baseline", () => {
    const summary = makeSummary({ requestCount: 1000, errorCount: 20, errorRate: 0.02 });
    expect(shouldShowAccountErrorChip(summary, { fleetErrorCount: 0, fleetRequestCount: 1000 })).toBe(false);
    expect(shouldShowAccountErrorChip(summary, { fleetErrorCount: 0, fleetRequestCount: 0 })).toBe(false);
    expect(
      shouldShowAccountErrorChip(
        makeSummary({ requestCount: 0, errorCount: 20, errorRate: 0 }),
        { fleetErrorCount: 1, fleetRequestCount: 100 },
      ),
    ).toBe(false);
  });
});

describe("AccountErrorChip", () => {
  beforeEach(() => {
    useAuthStore.setState({ permissions: ADMIN_PERMISSIONS });
  });

  afterEach(() => {
    useAuthStore.setState({ permissions: [] });
  });

  it("is hidden without a query client", () => {
    render(<AccountErrorChip accountId="acc_sw1" />);
    expect(screen.queryByTestId("account-error-chip-acc_sw1")).not.toBeInTheDocument();
  });

  it("renders the 24h error chip when the frozen rule matches", async () => {
    server.use(http.get("/api/accounts/error-summary", () => HttpResponse.json(makeResponse())));
    renderWithClient(<AccountErrorChip accountId="acc_sw1" />);

    const chip = await screen.findByTestId("account-error-chip-acc_sw1");
    expect(chip).toHaveTextContent("243 errors · 18.6%");
  });

  it("stays hidden below the rule threshold", async () => {
    server.use(
      http.get("/api/accounts/error-summary", () =>
        HttpResponse.json(
          makeResponse({
            accounts: [makeSummary({ requestCount: 1303, errorCount: 19, errorRate: 19 / 1303 })],
          }),
        ),
      ),
    );
    renderWithClient(<AccountErrorChip accountId="acc_sw1" />);

    await waitFor(() => {
      expect(screen.queryByTestId("account-error-chip-acc_sw1")).not.toBeInTheDocument();
    });
  });
});

describe("AccountErrorSummaryPanel", () => {
  beforeEach(() => {
    useAuthStore.setState({ permissions: ADMIN_PERMISSIONS });
  });

  afterEach(() => {
    useAuthStore.setState({ permissions: [] });
  });

  it("shows classes, top codes, last error and request-log link without a routing selector", async () => {
    server.use(http.get("/api/accounts/error-summary", () => HttpResponse.json(makeResponse())));
    renderWithClient(<AccountErrorSummaryPanel accountId="acc_sw1" />);

    expect(await screen.findByText(/243 of 1303 requests failed/)).toBeInTheDocument();
    const panel = screen.getByTestId("account-error-summary-panel");
    expect(panel).toHaveTextContent("Errors (24h)");
    expect(screen.getByTestId("error-class-overloaded")).toHaveTextContent("server_is_overloaded");
    expect(screen.getByTestId("error-class-auth")).toHaveTextContent(
      "invalid_api_key, member_auth_rejected, token_expired",
    );
    expect(panel).toHaveTextContent("server_is_overloaded");
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();

    const link = screen.getByRole("link", { name: /View in Request Logs/ });
    const href = link.getAttribute("href") ?? "";
    expect(href).toContain("/dashboard?");
    expect(href).toContain("timeframe=24h");
    expect(href).toContain("accountId=acc_sw1");
    expect(href).toContain("status=error");
    expect(href).toContain("status=rate_limit");
    expect(href).toContain("status=quota");
  });

  it("shows an empty-state last error when the account has no errors", async () => {
    server.use(
      http.get("/api/accounts/error-summary", () =>
        HttpResponse.json(
          makeResponse({
            accounts: [
              makeSummary({
                requestCount: 10,
                errorCount: 0,
                errorRate: 0,
                lastErrorAt: null,
                lastErrorCode: null,
                classes: [],
              }),
            ],
          }),
        ),
      ),
    );
    renderWithClient(<AccountErrorSummaryPanel accountId="acc_sw1" />);

    expect(await screen.findByText("No errors in the last 24h")).toBeInTheDocument();
    expect(screen.getByTestId("account-error-summary-panel")).toBeInTheDocument();
  });

  it("stays visible with a loading state while the summary is pending", async () => {
    let release: (() => void) | undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get("/api/accounts/error-summary", async () => {
        await gate;
        return HttpResponse.json(makeResponse());
      }),
    );
    renderWithClient(<AccountErrorSummaryPanel accountId="acc_sw1" />);

    expect(await screen.findByTestId("account-error-summary-loading")).toBeInTheDocument();
    expect(screen.getByTestId("account-error-summary-panel")).toHaveTextContent("Errors (24h)");
    release?.();
    expect(await screen.findByText(/243 of 1303 requests failed/)).toBeInTheDocument();
  });

  it("stays visible with an error state when the API fails", async () => {
    server.use(
      http.get("/api/accounts/error-summary", () =>
        HttpResponse.json({ error: { code: "boom", message: "boom" } }, { status: 500 }),
      ),
    );
    renderWithClient(<AccountErrorSummaryPanel accountId="acc_sw1" />);

    expect(await screen.findByTestId("account-error-summary-error")).toHaveTextContent(
      "Could not load 24h errors.",
    );
    expect(screen.getByTestId("account-error-summary-panel")).toHaveTextContent("Errors (24h)");
  });

  it("clears populated cached data on a 403 response", async () => {
    server.use(
      http.get("/api/accounts/error-summary", () =>
        HttpResponse.json({ error: { code: "permission_required", message: "Forbidden" } }, { status: 403 }),
      ),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    client.setQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY, makeResponse());
    client.getQueryCache().find({ queryKey: [...ACCOUNT_ERROR_SUMMARY_QUERY_KEY], exact: true })?.invalidate();
    renderWithClient(<AccountErrorSummaryPanel accountId="acc_sw1" />, client);

    expect(await screen.findByTestId("account-error-summary-error")).toHaveTextContent(
      "Could not load 24h errors.",
    );
    await waitFor(() => {
      expect(client.getQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY)).toBeUndefined();
    });
  });
});
