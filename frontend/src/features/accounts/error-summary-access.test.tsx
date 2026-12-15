import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import {
  AccountErrorChip,
  AccountErrorSummaryPanel,
} from "@/features/accounts/components/account-error-summary";
import {
  ACCOUNT_ERROR_SUMMARY_QUERY_KEY,
  type AccountErrorSummaryResponse,
} from "@/features/accounts/error-summary-api";
import {
  installAccessCacheEviction,
} from "@/features/auth/access-cache-eviction";
import { useAuthStore } from "@/features/auth/hooks/use-auth";
import { ADMIN_PERMISSIONS } from "@/test/mocks/factories";
import { server } from "@/test/mocks/server";

const SUMMARY: AccountErrorSummaryResponse = {
  accounts: [
    {
      accountId: "acc_sw1",
      kind: "chatgpt",
      requestCount: 1303,
      errorCount: 243,
      cancelledCount: 0,
      errorRate: 243 / 1303,
      lastErrorAt: "2026-12-15T10:20:30Z",
      lastErrorCode: "server_is_overloaded",
      classes: [{ class: "overloaded", count: 174, topCodes: ["server_is_overloaded"] }],
    },
  ],
  fleetErrorRate: 0.05,
  fleetErrorCount: 130,
  fleetRequestCount: 2600,
  generatedAt: "2026-12-15T12:00:00Z",
};

function renderWithClient(ui: React.ReactNode, client: QueryClient) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const READ_LESS_PERMISSIONS = ADMIN_PERMISSIONS.filter((permission) => !permission.startsWith("accounts:read"));

describe("error-summary accounts:read gating", () => {
  beforeEach(() => {
    useAuthStore.setState({ permissions: ADMIN_PERMISSIONS });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    useAuthStore.setState({ permissions: [] });
  });

  it("evicts the cached error summary when accounts:read is lost", () => {
    const client = new QueryClient();
    client.setQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY, SUMMARY);
    const unsubscribe = installAccessCacheEviction(client);

    useAuthStore.setState({ permissions: READ_LESS_PERMISSIONS });

    expect(client.getQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY)).toBeUndefined();
    unsubscribe();
  });

  it("hides cached chip and panel and does not fetch without accounts:read", async () => {
    let calls = 0;
    server.use(
      http.get("/api/accounts/error-summary", () => {
        calls += 1;
        return HttpResponse.json(SUMMARY);
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY, SUMMARY);
    useAuthStore.setState({ permissions: READ_LESS_PERMISSIONS });

    renderWithClient(
      <>
        <AccountErrorChip accountId="acc_sw1" />
        <AccountErrorSummaryPanel accountId="acc_sw1" />
      </>,
      client,
    );

    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId("account-error-chip-acc_sw1")).not.toBeInTheDocument();
    expect(screen.queryByTestId("account-error-summary-panel")).not.toBeInTheDocument();
    expect(calls).toBe(0);
  });

  it("downgrade from a populated cache hides the chip and evicts the query", async () => {
    server.use(http.get("/api/accounts/error-summary", () => HttpResponse.json(SUMMARY)));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const unsubscribe = installAccessCacheEviction(client);
    renderWithClient(<AccountErrorChip accountId="acc_sw1" />, client);

    expect(await screen.findByTestId("account-error-chip-acc_sw1")).toBeInTheDocument();
    expect(client.getQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY)).toEqual(SUMMARY);

    act(() => {
      useAuthStore.setState({ permissions: READ_LESS_PERMISSIONS });
    });

    await waitFor(() => {
      expect(screen.queryByTestId("account-error-chip-acc_sw1")).not.toBeInTheDocument();
    });
    expect(client.getQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY)).toBeUndefined();
    unsubscribe();
  });

  it("a late 403 from an evicted old query does not clear a replacement query's data", async () => {
    let releaseOld: (() => void) | undefined;
    const oldGate = new Promise<void>((resolve) => {
      releaseOld = resolve;
    });
    const calls: Array<RequestInit | undefined> = [];
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      calls.push(init);
      if (calls.length === 1) {
        await oldGate;
        return new Response(
          JSON.stringify({ error: { code: "permission_required", message: "Forbidden" } }),
          { status: 403, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify(SUMMARY), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    const firstView = renderWithClient(<AccountErrorSummaryPanel accountId="acc_sw1" />, client);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(calls[0]?.signal).toBeInstanceOf(AbortSignal);
    firstView.unmount();
    client.removeQueries({ queryKey: [...ACCOUNT_ERROR_SUMMARY_QUERY_KEY], exact: true });

    renderWithClient(<AccountErrorSummaryPanel accountId="acc_sw1" />, client);
    expect(await screen.findByText(/243 of 1303 requests failed/)).toBeInTheDocument();
    expect(client.getQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY)).toEqual(SUMMARY);

    releaseOld?.();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await new Promise((resolve) => setTimeout(resolve, 20));

    expect(client.getQueryData(ACCOUNT_ERROR_SUMMARY_QUERY_KEY)).toEqual(SUMMARY);
    expect(screen.getByText(/243 of 1303 requests failed/)).toBeInTheDocument();
    expect(screen.queryByTestId("account-error-summary-error")).not.toBeInTheDocument();
  });

});
