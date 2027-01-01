import { expect, type APIResponse, type Page } from '@playwright/test';

const CAPTIONS =
  '1\n00:00:00,000 --> 00:00:03,000\nOne shared source for every language.\n\n' +
  '2\n00:00:04,000 --> 00:00:06,000\nIt has two captions.\n';

export async function signIn(page: Page) {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const status = await (await page.request.get('/api/v1/auth/status')).json();
  return { 'X-CSRF-Token': status.csrf_token as string };
}

async function answered(response: APIResponse) {
  expect(response.ok(), await response.text()).toBeTruthy();
  return response.json();
}

/** The requests of somebody who is not this tab. */
export function elsewhere(page: Page, headers: Record<string, string>) {
  const keyed = () => ({ ...headers, 'Idempotency-Key': crypto.randomUUID() });
  const api = {
    get: async (path: string) =>
      answered(await page.request.get(`/api/v1${path}`)),
    post: async (path: string, data: object) =>
      answered(
        await page.request.post(`/api/v1${path}`, { headers: keyed(), data })
      ),
    upload: async (sessionId: string, name: string, content: string | Buffer) =>
      answered(
        await page.request.post('/api/v1/uploads', {
          headers,
          multipart: {
            ...(sessionId ? { session_id: sessionId } : {}),
            file: {
              name,
              mimeType: name.endsWith('.srt')
                ? 'application/x-subrip'
                : 'video/webm',
              buffer: Buffer.from(content)
            }
          }
        })
      ),
    /** The film of a project that has captions already. */
    async recording(sessionId: string, name: string, content: Buffer) {
      const { source_asset_id } = await api.upload('', name, content);
      const { revision } = await api.get(`/sessions/${sessionId}`);
      return answered(
        await page.request.post(`/api/v1/sessions/${sessionId}/sources`, {
          headers: { ...headers, 'If-Match': `"${revision}"` },
          data: { source_asset_id, role: 'media' }
        })
      );
    },
    rename: async (sessionId: string, name: string) => {
      const { revision } = await api.get(`/sessions/${sessionId}`);
      return answered(
        await page.request.patch(`/api/v1/sessions/${sessionId}`, {
          headers: { ...headers, 'If-Match': `"${revision}"` },
          data: { name }
        })
      );
    },
    /** A subtitle project whose source captions are ready to be translated. */
    async captions(name: string, target_language?: string) {
      const { id } = await api.post('/sessions', {
        name,
        workflow_kind: 'subtitles',
        interface_mode: 'advanced',
        source_language: 'en',
        target_language,
        included_stages: ['transcribe', 'translate', 'export']
      });
      const { source_asset_id } = await api.upload(id, 'talk.srt', CAPTIONS);
      await api.post(`/sessions/${id}/sources/adopt-subtitles`, {
        source_asset_id,
        role: 'primary'
      });
      return id as string;
    },
    async languages(sessionId: string, name: string, codes: string[]) {
      const { items } = await api.get(
        `/sessions/${sessionId}/subtitles/catalog`
      );
      const { revision } = await api.get(`/sessions/${sessionId}`);
      const { project } = await api.post(
        `/sessions/${sessionId}/translation-project`,
        {
          name,
          expected_revision: revision,
          checkpoint_artifact_id: items.find(
            (item: { stage: string; state: string }) =>
              item.stage === 'transcription' && item.state === 'current'
          ).artifact_id
        }
      );
      return api.addLanguages(project, codes);
    },
    async addLanguages(
      project: { id: string; revision: number },
      codes: string[]
    ) {
      return (
        await api.post(`/translation-projects/${project.id}/branches`, {
          expected_revision: project.revision,
          targets: codes.map((target_language) => ({ target_language }))
        })
      ).project;
    }
  };
  return api;
}
