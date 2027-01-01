import { apiTimestamp } from './run-metrics';
/** What may use this account beside the person: assistants and tokens. */

export type ApiTokenRow = {
  id: string;
  label: string;
  token_prefix: string;
  scopes_json: string[];
  expires_at: string | null;
  principal_kind: string;
  client_id: string | null;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
  current?: boolean;
};

export type AssistantClientRow = {
  id: string;
  name: string;
  allowed_scopes: string[];
  created_at: string;
  last_used_at: string | null;
  expires_at?: string | null;
  revoked_at: string | null;
  current?: boolean;
};

export type AccountAccess = {
  key: string;
  kind: 'assistant' | 'token';
  id: string;
  name: string;
  detail: string;
  rights: string;
  createdAt: string;
  lastUsedAt: string | null;
  expiresAt: string | null;
};

/** The rights in words, the strongest first; what everybody has is left out. */
function rightsInWords(scopes: string[]): string {
  const has = (...names: string[]) =>
    names.some((name) => scopes.includes(name));
  if (has('app.admin')) return 'Everything, administration included';
  const words = [
    has('app.write') ? 'change projects' : '',
    has('app.run') ? 'start work' : '',
    // Starting work includes stopping it.
    has('app.cancel') && !has('app.run') ? 'stop work' : '',
    has('app.workspaces.enroll') ? 'create and join workspaces' : '',
    has('app.credentials.write') ? 'manage access' : '',
    has('manager.mutate') ? 'install and update programs' : '',
    has('manager.runtime') ? 'start and stop services' : ''
  ].filter(Boolean);
  if (!words.length) return 'May only read';
  const last = words.pop();
  return `May read, ${words.length ? `${words.join(', ')} and ${last}` : `and ${last}`}`.replace(
    'read, and',
    'read and'
  );
}

const isOver = (expiry: string | null | undefined, now: number) =>
  Boolean(expiry) && apiTimestamp(String(expiry)) <= now;

/**
 * One entry for each connection. An assistant has a client and the token it was
 * given: only the client is shown, since withdrawing it ends both.
 */
export function accountAccess(
  clients: AssistantClientRow[],
  tokens: ApiTokenRow[],
  now = Date.now()
): AccountAccess[] {
  const known = new Set(clients.map((client) => client.id));
  const assistants = clients
    .filter((client) => !client.revoked_at && !isOver(client.expires_at, now))
    .map((client): AccountAccess => ({
      key: `assistant:${client.id}`,
      kind: 'assistant',
      id: client.id,
      name: client.name,
      detail: 'Assistant',
      rights: rightsInWords(client.allowed_scopes),
      createdAt: client.created_at,
      lastUsedAt: client.last_used_at,
      expiresAt: client.expires_at ?? null
    }));
  const others = tokens
    .filter(
      (token) =>
        !token.revoked_at &&
        !isOver(token.expires_at, now) &&
        !(token.client_id && known.has(token.client_id))
    )
    .map((token): AccountAccess => ({
      key: `token:${token.id}`,
      kind: 'token',
      id: token.id,
      name: token.label || 'Token without a name',
      detail: `Token ${token.token_prefix}…`,
      rights: rightsInWords(token.scopes_json),
      createdAt: token.created_at,
      lastUsedAt: token.last_used_at,
      expiresAt: token.expires_at
    }));
  const latest = (item: AccountAccess) => item.lastUsedAt ?? item.createdAt;
  return [...assistants, ...others].sort((left, right) =>
    latest(right).localeCompare(latest(left))
  );
}
