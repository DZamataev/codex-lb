import { useMutation, useQueryClient } from "@tanstack/react-query";

import { createCodexLbMember, updateCodexLbMember } from "@/features/accounts/api";
import { invalidateAccountRelatedQueries } from "@/features/accounts/query-invalidation";
import type { CodexLbMemberUpdateRequest } from "@/features/accounts/schemas";

/** Create/update requests for codex-lb upstream members; both refresh the account list. */
export function useCodexLbMemberMutations() {
  const queryClient = useQueryClient();
  const createMemberMutation = useMutation({
    mutationFn: createCodexLbMember,
    onSuccess: () => invalidateAccountRelatedQueries(queryClient),
  });
  const updateMemberMutation = useMutation({
    mutationFn: ({ accountId, payload }: { accountId: string; payload: CodexLbMemberUpdateRequest }) =>
      updateCodexLbMember(accountId, payload),
    onSuccess: (data) => invalidateAccountRelatedQueries(queryClient, data.accountId),
  });
  return { createMemberMutation, updateMemberMutation };
}
