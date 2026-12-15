import type { AccountSummary } from "@/features/accounts/schemas";

/** True while the account's ``preserve`` still comes from the automatic switch. */
export function isAutoPreserved(account: AccountSummary): boolean {
  return account.routingPolicy === "preserve" && account.autoPreserve != null;
}

/** Localized "2 hours ago" for the automatic switch time. */
export function formatAutoPreservedAgo(iso: string, language: string | undefined, now: number = Date.now()): string {
  const seconds = Math.round((new Date(iso).getTime() - now) / 1000);
  const format = new Intl.RelativeTimeFormat(language, { numeric: "auto" });
  const abs = Math.abs(seconds);
  if (abs < 3600) return format.format(Math.round(seconds / 60), "minute");
  if (abs < 86_400) return format.format(Math.round(seconds / 3600), "hour");
  return format.format(Math.round(seconds / 86_400), "day");
}
