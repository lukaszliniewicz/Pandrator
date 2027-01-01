import {
  apiJson,
  setCsrfToken,
  typedApiJson,
  type ApiMutationAttempt,
  type ApiSchema
} from './api';
import type { ApiTokenRow, AssistantClientRow } from './account-access';

export type AccountRole = 'user' | 'administrator';

export type AccountRecord = ApiSchema<'AccountSummaryResponse'>;

export type AccountList = ApiSchema<'AccountListResponse'>;

export type PasswordResetLink = ApiSchema<'AccountResetIssueResponse'>;

export type PasswordLinkAccount = ApiSchema<'AccountResetCheckResponse'>;

export const accountApi = {
  list: () =>
    typedApiJson<'/api/v1/admin/users', 'get', AccountList>(
      '/api/v1/admin/users',
      'get'
    ),
  create: (
    body: ApiSchema<'AccountCreateRequest'>,
    attempt: ApiMutationAttempt
  ) =>
    typedApiJson<'/api/v1/admin/users', 'post', AccountRecord>(
      '/api/v1/admin/users',
      'post',
      { body, headers: attempt.headersFor('accounts:create', body) }
    ),
  update: (
    userId: string,
    body: ApiSchema<'AccountUpdateRequest'>,
    attempt: ApiMutationAttempt
  ) =>
    typedApiJson<'/api/v1/admin/users/{userId}', 'patch', AccountRecord>(
      '/api/v1/admin/users/{userId}',
      'patch',
      {
        path: { userId },
        body,
        headers: attempt.headersFor(`accounts:update:${userId}`, body)
      }
    ),
  issueResetLink: (userId: string, expectedAuthRevision: number) =>
    typedApiJson<
      '/api/v1/admin/users/{userId}/password-reset',
      'post',
      PasswordResetLink
    >('/api/v1/admin/users/{userId}/password-reset', 'post', {
      path: { userId },
      body: { expected_auth_revision: expectedAuthRevision }
    }),
  checkReset: (token: string) =>
    typedApiJson<
      '/api/v1/auth/password-reset/check',
      'post',
      PasswordLinkAccount
    >('/api/v1/auth/password-reset/check', 'post', { body: { token } }),
  redeemReset: (token: string, newPassword: string) =>
    typedApiJson<'/api/v1/auth/password-reset', 'post', void>(
      '/api/v1/auth/password-reset',
      'post',
      { body: { token, new_password: newPassword } }
    ),
  assistants: () =>
    apiJson<{ items: AssistantClientRow[] }>('/api/v1/auth/automation-clients'),
  tokens: () => apiJson<{ items: ApiTokenRow[] }>('/api/v1/auth/tokens'),
  withdrawAssistant: (clientId: string) =>
    apiJson<void>(
      `/api/v1/auth/automation-clients/${encodeURIComponent(clientId)}`,
      { method: 'DELETE' }
    ),
  withdrawToken: (tokenId: string) =>
    apiJson<void>(`/api/v1/auth/tokens/${encodeURIComponent(tokenId)}`, {
      method: 'DELETE'
    }),
  /** This browser stays signed in, with a new key for what it changes. */
  changePassword: async (body: {
    current_password: string;
    new_password: string;
    withdraw_access: boolean;
    /** Work under way stops with a new password; without this it is refused. */
    stop_work?: boolean;
  }) => {
    const answer = await apiJson<{
      csrf_token: string;
      access_withdrawn: boolean;
      withdrawn_assistants: number;
      withdrawn_tokens: number;
      withdrawn_links: number;
    }>('/api/v1/auth/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    setCsrfToken(answer.csrf_token);
    return answer;
  },
  signOutEverywhere: (userId: string, expectedAuthRevision: number) =>
    apiJson<AccountRecord>(
      `/api/v1/admin/users/${encodeURIComponent(userId)}/sign-out`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_auth_revision: expectedAuthRevision })
      }
    )
};
