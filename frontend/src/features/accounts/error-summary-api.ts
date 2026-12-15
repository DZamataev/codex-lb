import { QueryClientContext, useQuery, useQueryClient } from "@tanstack/react-query";
import { useContext } from "react";
import { z } from "zod";

import { usePermission } from "@/features/auth/hooks/use-auth";
import { ApiError, get } from "@/lib/api-client";

export const AccountErrorClassSummarySchema = z.object({
  class: z.string(),
  count: z.number().int().nonnegative(),
  topCodes: z.array(z.string()).default([]),
});

export const AccountErrorSummarySchema = z.object({
  accountId: z.string(),
  kind: z.string(),
  requestCount: z.number().int().nonnegative(),
  errorCount: z.number().int().nonnegative(),
  cancelledCount: z.number().int().nonnegative(),
  errorRate: z.number(),
  lastErrorAt: z.iso.datetime({ offset: true }).nullable(),
  lastErrorCode: z.string().nullable(),
  classes: z.array(AccountErrorClassSummarySchema).default([]),
});

export const AccountErrorSummaryResponseSchema = z.object({
  accounts: z.array(AccountErrorSummarySchema),
  fleetErrorRate: z.number(),
  fleetErrorCount: z.number().int().nonnegative(),
  fleetRequestCount: z.number().int().nonnegative(),
  generatedAt: z.iso.datetime({ offset: true }),
});

export type AccountErrorClassSummary = z.infer<typeof AccountErrorClassSummarySchema>;
export type AccountErrorSummary = z.infer<typeof AccountErrorSummarySchema>;
export type AccountErrorSummaryResponse = z.infer<typeof AccountErrorSummaryResponseSchema>;

export const ACCOUNT_ERROR_SUMMARY_QUERY_KEY = ["accounts", "error-summary"] as const;

// 20 errors and 10% are mirrored by ERROR_ALERT_MIN_* in app/modules/request_logs/error_summary.py
// (also the auto-preserve floor); keep both sides in step.
const CHIP_MIN_ERRORS = 20;
const CHIP_FLEET_MULTIPLIER = 3;

export function getAccountErrorSummary(signal?: AbortSignal) {
  return get(
    "/api/accounts/error-summary",
    AccountErrorSummaryResponseSchema,
    signal ? { signal } : undefined,
  );
}

export function shouldShowAccountErrorChip(
  summary: AccountErrorSummary,
  fleet: { fleetErrorCount: number; fleetRequestCount: number },
): boolean {
  if (summary.errorCount < CHIP_MIN_ERRORS || summary.requestCount <= 0) {
    return false;
  }
  // Exact integer comparisons: 10% floor, then 3× the fleet error rate.
  if (summary.errorCount * 10 >= summary.requestCount) {
    return true;
  }
  return (
    fleet.fleetErrorCount > 0 &&
    fleet.fleetRequestCount > 0 &&
    summary.errorCount * fleet.fleetRequestCount >=
      CHIP_FLEET_MULTIPLIER * fleet.fleetErrorCount * summary.requestCount
  );
}

export function useOptionalQueryClient() {
  return useContext(QueryClientContext);
}

export function useAccountErrorSummary() {
  const canReadAccounts = usePermission("accounts:read");
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: ACCOUNT_ERROR_SUMMARY_QUERY_KEY,
    queryFn: async ({ signal }) => {
      const queryCache = queryClient.getQueryCache();
      const queryAtStart = queryCache.find({
        queryKey: [...ACCOUNT_ERROR_SUMMARY_QUERY_KEY],
        exact: true,
      });
      try {
        return await getAccountErrorSummary(signal);
      } catch (error) {
        if (error instanceof ApiError && error.status === 403 && !signal.aborted) {
          // Access can be revoked server-side before the session refresh lands.
          // Clear only the still-current query instance that made this request,
          // never a replacement query created after eviction.
          const currentQuery = queryCache.find({
            queryKey: [...ACCOUNT_ERROR_SUMMARY_QUERY_KEY],
            exact: true,
          });
          if (currentQuery !== undefined && currentQuery === queryAtStart) {
            currentQuery.setState({ data: undefined, dataUpdatedAt: 0 });
          }
        }
        throw error;
      }
    },
    enabled: canReadAccounts,
    staleTime: 15_000,
    refetchInterval: canReadAccounts ? 60_000 : false,
    refetchIntervalInBackground: false,
  });
}
