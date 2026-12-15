import { AlertTriangle, ArrowUpRight } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { AlertMessage } from "@/components/alert-message";
import { usePermission } from "@/features/auth/hooks/use-auth";
import {
  shouldShowAccountErrorChip,
  useAccountErrorSummary,
  useOptionalQueryClient,
  type AccountErrorSummary,
} from "@/features/accounts/error-summary-api";
import { useDateDisplayFormatStore } from "@/hooks/use-date-format";
import { formatDateTimeInline } from "@/utils/formatters";

function buildRequestLogsHref(accountId: string): string {
  const params = new URLSearchParams();
  params.set("timeframe", "24h");
  params.append("accountId", accountId);
  for (const status of ["error", "rate_limit", "quota"]) {
    params.append("status", status);
  }
  return `/dashboard?${params.toString()}`;
}

function AccountErrorChipWithQuery({ accountId }: { accountId: string }) {
  const { t } = useTranslation();
  const query = useAccountErrorSummary();
  const data = query.data;
  const summary = data?.accounts.find((account) => account.accountId === accountId);
  if (!data || !summary || !shouldShowAccountErrorChip(summary, data)) {
    return null;
  }
  const percent = summary.requestCount > 0 ? (summary.errorCount / summary.requestCount) * 100 : 0;
  const percentLabel = `${percent.toFixed(1)}%`;
  return (
    <span
      data-testid={`account-error-chip-${accountId}`}
      title={t("accounts.errorChip.title", {
        count: summary.errorCount,
        requests: summary.requestCount,
        percent: percentLabel,
      })}
      className="inline-flex shrink-0 items-center gap-1 rounded-full border border-destructive/30 bg-destructive/10 px-1.5 py-0.5 text-[10px] font-medium text-destructive"
    >
      <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
      {t("accounts.errorChip.label", {
        count: summary.errorCount,
        percent: percentLabel,
      })}
    </span>
  );
}

export function AccountErrorChip({ accountId }: { accountId: string }) {
  const queryClient = useOptionalQueryClient();
  const canReadAccounts = usePermission("accounts:read");
  if (!queryClient || !canReadAccounts) {
    return null;
  }
  return <AccountErrorChipWithQuery accountId={accountId} />;
}

export type AccountErrorSummaryPanelProps = {
  accountId: string;
};

function ErrorSummaryShell({ children }: { children: React.ReactNode }) {
  const { t } = useTranslation();
  return (
    <div
      data-testid="account-error-summary-panel"
      className="space-y-3 rounded-lg border p-3 text-sm"
    >
      <p className="font-medium">
        {t("accounts.errorSummary.title")}
      </p>
      {children}
    </div>
  );
}

function ErrorClassesList({ summary }: { summary: AccountErrorSummary }) {
  const { t } = useTranslation();
  if (summary.classes.length === 0) {
    return null;
  }
  return (
    <div>
      <p className="text-xs font-medium text-muted-foreground">
        {t("accounts.errorSummary.classes")}
      </p>
      <ul className="mt-1 space-y-1">
        {summary.classes.map((item) => (
          <li
            key={item.class}
            data-testid={`error-class-${item.class}`}
            className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 rounded-md bg-muted/40 px-2 py-1 text-xs"
          >
            <span className="font-medium">{item.class}</span>
            <span className="tabular-nums">{item.count}</span>
            {item.topCodes.length > 0 ? (
              <span className="w-full truncate font-mono text-[11px] text-muted-foreground">
                {item.topCodes.join(", ")}
              </span>
            ) : null}
          </li>
        ))}
      </ul>
    </div>
  );
}

function AccountErrorSummaryPanelWithQuery({ accountId }: AccountErrorSummaryPanelProps) {
  const { t } = useTranslation();
  const dateDisplayFormat = useDateDisplayFormatStore((s) => s.dateDisplayFormat);
  const query = useAccountErrorSummary();

  if (query.isPending) {
    return (
      <ErrorSummaryShell>
        <p data-testid="account-error-summary-loading" className="text-xs text-muted-foreground">
          {t("accounts.errorSummary.loading")}
        </p>
      </ErrorSummaryShell>
    );
  }
  if (query.isError) {
    return (
      <ErrorSummaryShell>
        <div data-testid="account-error-summary-error">
          <AlertMessage variant="error">{t("accounts.errorSummary.loadFailed")}</AlertMessage>
        </div>
      </ErrorSummaryShell>
    );
  }
  const data = query.data;
  const summary = data?.accounts.find((account) => account.accountId === accountId);
  if (!data || !summary) {
    return (
      <ErrorSummaryShell>
        <p className="text-xs text-muted-foreground">{t("accounts.errorSummary.noData")}</p>
      </ErrorSummaryShell>
    );
  }
  const errorRateLabel = `${(summary.errorRate * 100).toFixed(1)}%`;
  const fleetRateLabel = `${(data.fleetErrorRate * 100).toFixed(1)}%`;

  return (
    <div
      data-testid="account-error-summary-panel"
      className="space-y-3 rounded-lg border p-3 text-sm"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <p className="font-medium">
            {t("accounts.errorSummary.title")}
          </p>
          <p className="text-xs text-muted-foreground">
            {t("accounts.errorSummary.summary", {
              errors: summary.errorCount,
              requests: summary.requestCount,
              rate: errorRateLabel,
              cancelled: summary.cancelledCount,
            })}
          </p>
          <p className="text-xs text-muted-foreground">
            {t("accounts.errorSummary.fleetRate", { rate: fleetRateLabel })}
          </p>
        </div>
        <Link
          to={buildRequestLogsHref(accountId)}
          className="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
        >
          {t("accounts.errorSummary.viewLogs")}
          <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
        </Link>
      </div>

      <ErrorClassesList summary={summary} />

      <div>
        <p className="text-xs font-medium text-muted-foreground">
          {t("accounts.errorSummary.lastError")}
        </p>
        {summary.lastErrorCode ? (
          <p className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs">
            <span className="font-mono font-medium">{summary.lastErrorCode}</span>
            {summary.lastErrorAt ? (
              <span className="text-muted-foreground">
                {formatDateTimeInline(summary.lastErrorAt, dateDisplayFormat)}
              </span>
            ) : null}
          </p>
        ) : (
          <p className="mt-0.5 text-xs text-muted-foreground">
            {t("accounts.errorSummary.noErrors")}
          </p>
        )}
      </div>
    </div>
  );
}

export function AccountErrorSummaryPanel(props: AccountErrorSummaryPanelProps) {
  const queryClient = useOptionalQueryClient();
  const canReadAccounts = usePermission("accounts:read");
  if (!queryClient || !canReadAccounts) {
    return null;
  }
  return <AccountErrorSummaryPanelWithQuery {...props} />;
}
