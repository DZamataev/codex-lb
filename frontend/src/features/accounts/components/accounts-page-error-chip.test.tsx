import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import { AccountsPage } from "@/features/accounts/components/accounts-page";
import type { AccountSummary } from "@/features/accounts/schemas";
import { useAuthStore } from "@/features/auth/hooks/use-auth";
import { useAccountQuotaDisplayStore } from "@/hooks/use-account-quota-display";
import { ADMIN_PERMISSIONS } from "@/test/mocks/factories";
import { server } from "@/test/mocks/server";

vi.mock("@/features/accounts/components/account-routing-observation", () => ({
  AccountRoutingObservation: () => <div>Local routing observation</div>,
}));

vi.mock("@/features/accounts/hooks/use-accounts", () => ({
  useAccounts: vi.fn(),
  useAccountTrends: vi.fn(() => ({ data: null })),
  useAccountUsageResetCredits: vi.fn(() => ({
    data: { rateLimitResetCredits: { availableCount: 0 } },
    isFetching: false,
    error: null,
  })),
}));

vi.mock("@/features/accounts/hooks/use-codex-lb-members", () => {
  const idleMutation = { isPending: false, error: null, reset: vi.fn(), mutateAsync: vi.fn() };
  return {
    useCodexLbMemberMutations: () => ({ createMemberMutation: idleMutation, updateMemberMutation: idleMutation }),
  };
});

vi.mock("@/features/accounts/hooks/use-oauth", () => ({
  useOauth: vi.fn(() => ({
    state: {
      status: "idle",
      method: null,
      authorizationUrl: null,
      callbackUrl: null,
      verificationUrl: null,
      userCode: null,
      deviceAuthId: null,
      intervalSeconds: null,
      expiresInSeconds: null,
      errorMessage: null,
    },
    start: vi.fn(),
    complete: vi.fn(),
    manualCallback: vi.fn(),
    reset: vi.fn(),
  })),
}));

vi.mock("@/features/settings/hooks/use-settings", () => ({
  useSettings: vi.fn(() => ({
    settingsQuery: { data: { showResetCreditBadges: true, showResetCreditExpiryBadge: true }, error: null },
  })),
  useUpstreamProxyAdmin: vi.fn(() => ({
    upstreamProxyQuery: { data: null, error: null },
    accountBindingMutation: { isPending: false, error: null, mutateAsync: vi.fn() },
    testEndpointMutation: { isPending: false, error: null, mutateAsync: vi.fn() },
  })),
}));

const { useAccounts } = await import("@/features/accounts/hooks/use-accounts");
const mockedUseAccounts = useAccounts as unknown as ReturnType<typeof vi.fn>;

function idleMutation() {
  return { isPending: false, error: null, mutateAsync: vi.fn() };
}

function account(overrides: Partial<AccountSummary>): AccountSummary {
  return {
    accountId: "acc-error-chip",
    email: "chip@example.com",
    displayName: "Chip account",
    planType: "plus",
    status: "active",
    additionalQuotas: [],
    limitWarmupEnabled: false,
    ...overrides,
  };
}

describe("AccountsPage error chip", () => {
  beforeEach(() => {
    useAuthStore.setState({
      initialized: true,
      authenticated: true,
      role: "admin",
      permissions: ADMIN_PERMISSIONS,
      canWrite: true,
    });
    useAccountQuotaDisplayStore.setState({ quotaDisplay: "weekly" });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    useAuthStore.setState({ permissions: [] });
  });

  it("renders the 24h error chip in the account list item", async () => {
    mockedUseAccounts.mockReturnValue({
      accountsQuery: {
        data: [account({ accountId: "acc-sw1", displayName: "Noisy account" })],
        error: null,
        refetch: vi.fn(),
      },
      importMutation: idleMutation(),
      pauseMutation: idleMutation(),
      resumeMutation: idleMutation(),
      probeMutation: idleMutation(),
      usageResetMutation: idleMutation(),
      deleteMutation: idleMutation(),
      exportAuthMutation: idleMutation(),
      setAliasMutation: idleMutation(),
      subscriptionInfoMutation: idleMutation(),
      limitWarmupMutation: idleMutation(),
      routingPolicyMutation: idleMutation(),
      autoPreserveMutation: idleMutation(),
      updateMutation: idleMutation(),
      redeemAllResetCreditsMutation: idleMutation(),
    });
    server.use(
      http.get("/api/accounts/error-summary", () =>
        HttpResponse.json({
          accounts: [
            {
              accountId: "acc-sw1",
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
        }),
      ),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <AccountsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByTestId("account-error-chip-acc-sw1")).toHaveTextContent("243 errors · 18.6%");
  });

  it("shows a member's host and upstream label in account detail without the placeholder workspace line", async () => {
    const member = account({
      accountId: "codex_lb_1",
      kind: "codex_lb",
      alias: "clb",
      displayName: "clb",
      email: "codex-lb+1@clb.example.com.invalid",
      chatgptAccountId: null,
      planType: "codex_lb",
      upstreamBaseUrl: "https://clb.example.com:8443",
      memberHold: null,
    });
    mockedUseAccounts.mockReturnValue({
      accountsQuery: { data: [member], error: null, refetch: vi.fn() },
      importMutation: idleMutation(),
      pauseMutation: idleMutation(),
      resumeMutation: idleMutation(),
      probeMutation: idleMutation(),
      usageResetMutation: idleMutation(),
      deleteMutation: idleMutation(),
      exportAuthMutation: idleMutation(),
      setAliasMutation: idleMutation(),
      subscriptionInfoMutation: idleMutation(),
      limitWarmupMutation: idleMutation(),
      routingPolicyMutation: idleMutation(),
      autoPreserveMutation: idleMutation(),
      updateMutation: idleMutation(),
      redeemAllResetCreditsMutation: idleMutation(),
    });
    server.use(
      http.get("/api/accounts/error-summary", () =>
        HttpResponse.json({
          accounts: [],
          fleetErrorRate: 0,
          fleetErrorCount: 0,
          fleetRequestCount: 0,
          generatedAt: "2026-12-15T12:00:00Z",
        }),
      ),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/accounts?selected=codex_lb_1"]}>
          <AccountsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("clb.example.com:8443 | codex-lb upstream")).toBeInTheDocument();
    expect(screen.queryByText(/Personal \/ unknown workspace/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Codex lb/)).not.toBeInTheDocument();
    expect(screen.queryByText(/codex-lb\+1@clb\.example\.com\.invalid/)).not.toBeInTheDocument();
  });


  it("falls back to the member host when alias is unset and displayName is the placeholder email", async () => {
    const placeholder = "codex-lb+1@clb.example.com.invalid";
    const member = account({
      accountId: "codex_lb_2",
      kind: "codex_lb",
      alias: null,
      displayName: placeholder,
      email: placeholder,
      chatgptAccountId: null,
      planType: "codex_lb",
      upstreamBaseUrl: "https://clb.example.com:8443",
      memberHold: null,
    });
    mockedUseAccounts.mockReturnValue({
      accountsQuery: { data: [member], error: null, refetch: vi.fn() },
      importMutation: idleMutation(),
      pauseMutation: idleMutation(),
      resumeMutation: idleMutation(),
      probeMutation: idleMutation(),
      usageResetMutation: idleMutation(),
      deleteMutation: idleMutation(),
      exportAuthMutation: idleMutation(),
      setAliasMutation: idleMutation(),
      subscriptionInfoMutation: idleMutation(),
      limitWarmupMutation: idleMutation(),
      routingPolicyMutation: idleMutation(),
      autoPreserveMutation: idleMutation(),
      updateMutation: idleMutation(),
      redeemAllResetCreditsMutation: idleMutation(),
    });
    server.use(
      http.get("/api/accounts/error-summary", () =>
        HttpResponse.json({
          accounts: [],
          fleetErrorRate: 0,
          fleetErrorCount: 0,
          fleetRequestCount: 0,
          generatedAt: "2026-12-15T12:00:00Z",
        }),
      ),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/accounts?selected=codex_lb_2"]}>
          <AccountsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("clb.example.com:8443 | codex-lb upstream")).toBeInTheDocument();
    const detailHeading = screen.getByRole("heading", { level: 2 });
    expect(detailHeading).toHaveTextContent("clb.example.com:8443");
    expect(detailHeading).not.toHaveTextContent(placeholder);
  });

});
