import { ShieldAlert } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Switch } from "@/components/ui/switch";
import { formatAutoPreservedAgo, isAutoPreserved } from "@/features/accounts/auto-preserve";
import type { AccountRoutingPolicy, AccountSummary } from "@/features/accounts/schemas";
import { useDateDisplayFormatStore } from "@/hooks/use-date-format";
import { formatDateTimeInline } from "@/utils/formatters";

const ROUTING_POLICY_LABEL_KEYS: Record<AccountRoutingPolicy, string> = {
  burn_first: "common.routingPolicies.burnFirst",
  normal: "common.routingPolicies.normal",
  preserve: "common.routingPolicies.preserve",
};

export function AutoPreserveNotice({ account }: { account: AccountSummary }) {
  const { t, i18n } = useTranslation();
  const dateDisplayFormat = useDateDisplayFormatStore((s) => s.dateDisplayFormat);
  const marker = account.autoPreserve;
  if (!marker || !isAutoPreserved(account)) {
    return null;
  }
  const percent =
    marker.attemptCount > 0 ? `${((marker.faultCount / marker.attemptCount) * 100).toFixed(1)}%` : "0%";
  const values = {
    when: formatAutoPreservedAgo(marker.preservedAt, i18n.resolvedLanguage),
    faults: marker.faultCount,
    attempts: marker.attemptCount,
    percent,
    code: marker.topCodes[0],
    previous: t(ROUTING_POLICY_LABEL_KEYS[marker.previousPolicy]),
  };
  return (
    <div
      data-testid="account-auto-preserve-notice"
      role="status"
      className="flex items-start gap-2 rounded-md border border-sky-300 bg-sky-50 px-2.5 py-2 text-xs text-sky-800 dark:border-sky-500/30 dark:bg-sky-500/10 dark:text-sky-200"
    >
      <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <div className="min-w-0 space-y-0.5">
        <p title={formatDateTimeInline(marker.preservedAt, dateDisplayFormat)}>
          {marker.topCodes.length > 0
            ? t("accounts.autoPreserve.notice", values)
            : t("accounts.autoPreserve.noticeNoCode", values)}
        </p>
        <p className="text-sky-700/80 dark:text-sky-300/80">{t("accounts.autoPreserve.returnHint")}</p>
      </div>
    </div>
  );
}

export function AutoPreserveToggle({
  account,
  disabled,
  onChange,
}: {
  account: AccountSummary;
  disabled: boolean;
  onChange: (accountId: string, enabled: boolean) => void;
}) {
  const { t } = useTranslation();
  const id = `auto-preserve-${account.accountId}`;
  return (
    <label
      htmlFor={id}
      title={t("accounts.autoPreserve.toggleHint")}
      className="flex min-w-0 items-center justify-between gap-3"
    >
      <span className="truncate text-xs font-medium">{t("accounts.autoPreserve.toggle")}</span>
      <Switch
        id={id}
        className="shrink-0"
        checked={account.autoPreserveEnabled ?? false}
        disabled={disabled}
        onCheckedChange={(checked) => onChange(account.accountId, checked)}
      />
    </label>
  );
}
