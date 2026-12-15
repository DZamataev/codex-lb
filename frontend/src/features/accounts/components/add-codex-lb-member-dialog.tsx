import { useState } from "react";
import type { FormEvent } from "react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type {
  AccountRoutingPolicy,
  CodexLbMemberCreateRequest,
  CodexLbMemberUpdateRequest,
} from "@/features/accounts/schemas";

/** Present when editing an existing member; absent when adding one. */
export type CodexLbMemberDialogTarget = {
  accountId: string;
  alias: string;
  upstreamBaseUrl: string;
};

export type AddCodexLbMemberDialogProps = {
  open: boolean;
  busy: boolean;
  error: string | null;
  member?: CodexLbMemberDialogTarget | null;
  onOpenChange: (open: boolean) => void;
  onCreate: (payload: CodexLbMemberCreateRequest) => Promise<unknown>;
  onUpdate: (accountId: string, payload: CodexLbMemberUpdateRequest) => Promise<unknown>;
};

/** Add a codex-lb upstream as a pool member, or rename it / replace its API key. */
export function AddCodexLbMemberDialog(props: AddCodexLbMemberDialogProps) {
  // Remount per target so the form starts from that member's values.
  return <AddCodexLbMemberDialogContent key={props.member?.accountId ?? "new"} {...props} />;
}

function AddCodexLbMemberDialogContent({
  open,
  busy,
  error,
  member,
  onOpenChange,
  onCreate,
  onUpdate,
}: AddCodexLbMemberDialogProps) {
  const { t } = useTranslation();
  const editing = member != null;
  const [alias, setAlias] = useState(member?.alias ?? "");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [routingPolicy, setRoutingPolicy] = useState<AccountRoutingPolicy>("preserve");
  const [submitting, setSubmitting] = useState(false);
  const dialogBusy = busy || submitting;
  const aliasValue = alias.trim();
  const keyValue = apiKey.trim();
  const canSubmit = editing
    ? aliasValue.length > 0 && (aliasValue !== member.alias || keyValue.length > 0)
    : aliasValue.length > 0 && baseUrl.trim().length > 0 && keyValue.length > 0;

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canSubmit) return;
    setSubmitting(true);
    try {
      if (editing) {
        await onUpdate(member.accountId, {
          alias: aliasValue !== member.alias ? aliasValue : undefined,
          apiKey: keyValue || undefined,
        });
      } else {
        await onCreate({ alias: aliasValue, baseUrl: baseUrl.trim(), apiKey: keyValue, routingPolicy });
      }
      // The key never stays in component state after a successful save.
      setApiKey("");
      onOpenChange(false);
    } catch {
      // The page shows the request error; keep the form open for a retry.
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (dialogBusy) return;
        if (!nextOpen) setApiKey("");
        onOpenChange(nextOpen);
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {editing
              ? t("accounts.codexLbMember.editTitle", { defaultValue: "Edit codex-lb upstream" })
              : t("accounts.codexLbMember.addTitle", { defaultValue: "Add codex-lb upstream" })}
          </DialogTitle>
          <DialogDescription>
            {editing
              ? t("accounts.codexLbMember.editDescription", {
                  defaultValue: "Rename the member or replace its API key. A new key clears any hold. The base URL cannot change; delete and re-add the member to move it.",
                })
              : t("accounts.codexLbMember.addDescription", {
                  defaultValue: "Use another codex-lb instance as one pool member. Its quota is shown on its own card and is not added to the pool totals.",
                })}
          </DialogDescription>
        </DialogHeader>

        <form className="space-y-4" aria-busy={dialogBusy} onSubmit={handleSubmit}>
          <div className="space-y-2">
            <Label htmlFor="codex-lb-member-alias">
              {t("accounts.codexLbMember.name", { defaultValue: "Name" })}
            </Label>
            <Input
              id="codex-lb-member-alias"
              value={alias}
              maxLength={255}
              disabled={dialogBusy}
              onChange={(event) => setAlias(event.currentTarget.value)}
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor="codex-lb-member-base-url">
              {t("accounts.codexLbMember.baseUrl", { defaultValue: "Base URL" })}
            </Label>
            <Input
              id="codex-lb-member-base-url"
              type="url"
              placeholder="https://codex-lb.example.com"
              value={editing ? member.upstreamBaseUrl : baseUrl}
              readOnly={editing}
              disabled={dialogBusy || editing}
              onChange={(event) => setBaseUrl(event.currentTarget.value)}
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor="codex-lb-member-api-key">
              {editing
                ? t("accounts.codexLbMember.newApiKey", { defaultValue: "New API key (leave empty to keep the current one)" })
                : t("accounts.codexLbMember.apiKey", { defaultValue: "API key" })}
            </Label>
            <Input
              id="codex-lb-member-api-key"
              type="password"
              autoComplete="new-password"
              value={apiKey}
              disabled={dialogBusy}
              onChange={(event) => setApiKey(event.currentTarget.value)}
            />
          </div>

          {!editing ? (
            <div className="space-y-2">
              <Label htmlFor="codex-lb-member-routing-policy">{t("accounts.actions.routingPolicy")}</Label>
              <Select
                value={routingPolicy}
                onValueChange={(value) => setRoutingPolicy(value as AccountRoutingPolicy)}
                disabled={dialogBusy}
              >
                <SelectTrigger id="codex-lb-member-routing-policy" size="sm" className="h-8 w-full text-xs">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="burn_first">{t("common.routingPolicies.burnFirst")}</SelectItem>
                  <SelectItem value="normal">{t("common.routingPolicies.normal")}</SelectItem>
                  <SelectItem value="preserve">{t("common.routingPolicies.preserve")}</SelectItem>
                </SelectContent>
              </Select>
            </div>
          ) : null}

          {error ? (
            <p className="rounded-md border border-destructive/30 bg-destructive/10 px-2 py-1 text-xs text-destructive">
              {error}
            </p>
          ) : null}

          <DialogFooter>
            <Button type="submit" disabled={dialogBusy || !canSubmit}>
              {editing ? t("common.actions.save", { defaultValue: "Save" }) : t("common.actions.add", { defaultValue: "Add" })}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
