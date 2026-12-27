import { expect, type Page, type Route } from '@playwright/test';

type Row = Record<string, unknown> & {
  id: string;
  ordinal: number;
  revision: number;
  text: string;
  marked: boolean;
  takes: { id: string; is_active: boolean }[];
};

/** A project whose segment routes check revisions as the server does. */
export async function openGeneration(
  page: Page,
  total: number,
  options: {
    row?: (n: number) => Record<string, unknown>;
    routes?: (sessionId: string) => Promise<void>;
  } = {}
) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const created = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      interface_mode: 'advanced',
      name: `Refused edits ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  const id = (await created.json()).id as string;
  const take = (n: number, k: number) => ({
    id: `t${n}-${k}`,
    generation_run_id: null,
    artifact_id: `a${n}-${k}`,
    kind: 'tts',
    status: 'completed',
    is_active: k === 1,
    revision: 1,
    created_at: `2026-01-0${k}T00:00:00Z`
  });
  const rows: Row[] = Array.from({ length: total }, (_, n) => ({
    id: `s${n}`,
    ordinal: n,
    revision: 1,
    node_kind: 'paragraph',
    text: `Block ${n + 1} text.`,
    optimized_text: null,
    marked: false,
    removed: false,
    status: 'completed',
    source_segment_ids: [],
    takes: [take(n, 1), take(n, 2)],
    ...options.row?.(n)
  }));
  const writes: { id: string; revision: number; body: unknown }[] = [];
  const server = { rows, writes, refuse: false };
  await page.route(`**/api/v1/sessions/${id}/generation-runs*`, (route) =>
    route.fulfill({ json: { items: [] } })
  );
  await page.route(
    `**/api/v1/sessions/${id}/generation-segments?*`,
    (route) => {
      const query = new URL(route.request().url()).searchParams;
      let list = rows;
      if (query.get('marked')) list = list.filter((row) => row.marked);
      const find = query.get('q')?.toLowerCase();
      if (find)
        list = list
          .filter((row) => row.text.toLowerCase().includes(find))
          .map((row) => {
            const start = row.text.toLowerCase().indexOf(find);
            return {
              ...row,
              search_matches: [{ start, end: start + find.length }]
            };
          });
      if (query.has('around_ordinal'))
        list = list.filter(
          (row) => row.ordinal === Number(query.get('around_ordinal'))
        );
      const cursor = Number(query.get('cursor') ?? 0);
      const end = Number(query.get('end_ordinal') ?? 1e9);
      const matching = list.filter(
        (row) => row.ordinal >= cursor && row.ordinal <= end
      );
      const items = matching.slice(0, Number(query.get('limit') ?? 100));
      return route.fulfill({
        json: {
          items,
          total,
          next_cursor:
            items.length < matching.length ? items.at(-1)!.ordinal + 1 : null,
          plan_revision_id: 'plan-a'
        }
      });
    }
  );
  await page.route('**/api/v1/generation-segments/**', (route: Route) => {
    const [, , , , rowId, kind, takeId] = new URL(
      route.request().url()
    ).pathname.split('/');
    const row = rows.find((item) => item.id === rowId)!;
    const revision = Number(
      route.request().headers()['if-match'].replaceAll('"', '')
    );
    const body = route.request().postDataJSON();
    writes.push({ id: rowId, revision, body });
    if (server.refuse || revision !== row.revision)
      return route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'revision_conflict',
            message: 'Generation segment changed in another client.'
          }
        }
      });
    row.revision += 1;
    if (kind === 'takes') {
      row.takes = row.takes.map((item) => ({
        ...item,
        is_active: item.id === takeId
      }));
      return route.fulfill({
        json: { id: row.id, active_take_id: takeId, revision: row.revision }
      });
    }
    Object.assign(row, body);
    return route.fulfill({ json: { ...row, plan_revision_id: 'plan-a' } });
  });
  await options.routes?.(id);
  await page.goto(`/sessions/${id}/generation`);
  await expect(page.locator('tr[data-segment-id="s2"]')).toBeVisible();
  return server;
}
