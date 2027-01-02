import { expect, test, type Page } from '@playwright/test';

async function seed(page: Page, prefix = 'Scrooge') {
  await page.goto('/voices');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(
    page.getByRole('heading', { name: 'Voice library', exact: true })
  ).toBeVisible();
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const name = `${prefix} ${crypto.randomUUID()}`;
  const response = await page.request.post('/api/v1/voices', {
    headers,
    data: {
      name,
      voice_category: 'male',
      language: 'en',
      description: 'A low, warm character voice.',
      profile: {
        pitch: 'low',
        textures: ['warm'],
        languages: [
          {
            language: 'en',
            accent: 'Scottish',
            evidence: { source: 'user', status: 'described' }
          }
        ]
      }
    }
  });
  expect(response.ok()).toBeTruthy();
  return { name, headers, voice: await response.json() };
}

/** A voice can be in the list before the search begins, and the search then replaces what was opened meanwhile. */
async function search(page: Page, name: string) {
  const answered = page.waitForResponse((response) =>
    new URL(response.url()).searchParams.has('query')
  );
  await page.getByLabel('Search voices', { exact: true }).fill(name);
  await answered;
}

test('catalog profiles, dirty-state protection and collections persist', async ({
  page
}) => {
  const { name, voice } = await seed(page);
  await page.getByLabel('Search voices', { exact: true }).fill(name);
  await page.getByRole('button', { name, exact: true }).click();
  await page.getByRole('button', { name: 'Edit profile', exact: true }).click();
  await page
    .getByLabel('Description', { exact: true })
    .fill('Warm Scottish narration and dialogue.');
  await page
    .getByRole('button', { name: 'Back to voices', exact: true })
    .click();
  const guard = page.getByRole('dialog', {
    name: 'Keep your profile changes?'
  });
  await expect(guard).toBeVisible();
  await guard.getByRole('button', { name: 'Keep editing' }).click();
  await page.getByRole('button', { name: 'Save profile', exact: true }).click();
  await expect(
    page.getByText('Voice profile saved.', { exact: true })
  ).toBeVisible();
  await page
    .getByRole('button', { name: 'Back to voices', exact: true })
    .click();
  await expect(page.getByLabel('Search voices')).toHaveValue(name);
  await page
    .getByRole('button', { name: 'Create collection', exact: true })
    .click();
  const group = `Christmas Carol ${crypto.randomUUID()}`;
  await page.getByLabel('Collection name', { exact: true }).fill(group);
  await page
    .locator('form')
    .getByRole('button', { name: 'Create collection', exact: true })
    .click();
  await expect(
    page.getByRole('heading', { name: 'No voices match yet' })
  ).toBeVisible();
  await page
    .getByRole('combobox', { name: 'Collection', exact: true })
    .selectOption('');
  await page.getByRole('button', { name, exact: true }).click();
  await page.getByRole('checkbox', { name: group, exact: true }).check();
  await page
    .getByRole('button', { name: 'Back to voices', exact: true })
    .click();
  await page
    .getByRole('combobox', { name: 'Collection', exact: true })
    .selectOption({ label: `${group} (1)` });
  await expect(page.getByRole('button', { name, exact: true })).toBeVisible();
  const result = await (
    await page.request.get(`/api/v1/voice-catalog?query=${voice.id}`)
  ).json();
  expect(result.items[0].description).toBe(
    'Warm Scottish narration and dialogue.'
  );
  expect(result.items[0].collections[0].name).toBe(group);
});

test('phone filters are usable without horizontal overflow and restore focus', async ({
  page
}) => {
  const { name } = await seed(
    page,
    'VeryLongVoiceNameWithoutWordBreaks'.repeat(2)
  );
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByLabel('Search voices').fill(name);
  await expect(page.getByRole('button', { name, exact: true })).toBeVisible();
  const collection = await page
    .getByRole('combobox', { name: 'Collection', exact: true })
    .boundingBox();
  expect(collection?.width).toBeGreaterThan(140);
  await page.getByRole('button', { name: 'Filters', exact: true }).click();
  const drawer = page.getByRole('dialog', { name: 'Voice filters' });
  await drawer.getByLabel('Accent', { exact: true }).fill('Scottish');
  await drawer
    .getByRole('button', { name: 'Show 1 voices', exact: true })
    .click();
  await expect(drawer).toBeHidden();
  await expect(
    page.getByRole('button', { name: 'Filters (1)', exact: true })
  ).toBeFocused();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth
    )
  ).toBeTruthy();
  await page.getByRole('button', { name, exact: true }).click();
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth
    )
  ).toBeTruthy();
  await page
    .getByRole('button', { name: 'Back to voices', exact: true })
    .click();
  await page
    .getByRole('button', { name: 'Add reference', exact: true })
    .click();
  await expect(
    page.getByRole('heading', { name: 'Add a reference voice' })
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Pre-built voices', exact: true })
  ).toBeHidden();
  const addButton = await page
    .getByRole('button', { name: 'Add voice', exact: true })
    .boundingBox();
  expect(addButton).not.toBeNull();
  expect(addButton!.x + addButton!.width).toBeLessThanOrEqual(390);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth
    )
  ).toBeTruthy();
});

test('a list that changed starts again instead of showing voices twice', async ({
  page
}) => {
  const { name } = await seed(page, 'Restart');
  // Opened anew, so that the voice made just now is not told to the page as a change.
  await page.reload();
  let further = 0;
  await page.route('**/api/v1/voice-catalog?*', async (route) => {
    const response = await route.fetch({
      url: route
        .request()
        .url()
        .replace(/([?&])cursor=[^&]*/, '$1')
    });
    const body = await response.json();
    if (new URL(route.request().url()).searchParams.has('cursor')) {
      further += 1;
      body.cursor_reset = 'The catalog changed; showing the first page.';
      body.next_cursor = null;
      body.items = body.items.map((item: { key: string }) => ({
        ...item,
        key: `${item.key}-new`,
        name: `${name} renamed`
      }));
    } else {
      body.next_cursor = 'older';
    }
    await route.fulfill({ response, json: body });
  });
  await search(page, name);
  const voice = page.getByRole('button', { name, exact: true });
  await expect(voice).toHaveCount(1);
  await page.getByRole('button', { name: 'Load more voices' }).click();
  await expect(
    page.getByText('The list changed, so it starts from the top again.')
  ).toBeVisible();
  await expect(
    page.getByRole('button', { name: `${name} renamed`, exact: true })
  ).toHaveCount(1);
  await expect(voice).toHaveCount(0);
  expect(further).toBe(1);
});

test('further voices stay open when a voice is added elsewhere', async ({
  page
}) => {
  const { name, headers } = await seed(page, 'Further');
  await page.route('**/api/v1/voice-catalog?*', async (route) => {
    const wanted = new URL(route.request().url());
    const further = wanted.searchParams.has('cursor');
    wanted.searchParams.delete('cursor');
    const response = await route.fetch({ url: wanted.toString() });
    const body = await response.json();
    // Pages of one voice: the one that was added last, then an older one.
    body.items = further
      ? [{ ...body.items[0], key: 'older', id: 'older', name: `${name} older` }]
      : body.items.slice(-1);
    body.next_cursor = further ? null : 'older';
    await route.fulfill({ response, json: body });
  });
  await page.reload();
  await search(page, name);
  const voice = (label: string) =>
    page.getByRole('button', { name: label, exact: true });
  await expect(voice(name)).toHaveCount(1);
  await page.getByRole('button', { name: 'Load more voices' }).click();
  await expect(voice(`${name} older`)).toBeVisible();
  const added = await page.request.post('/api/v1/voices', {
    headers,
    data: { name: `${name} added`, language: 'en' }
  });
  expect(added.ok()).toBeTruthy();
  await expect(voice(`${name} added`)).toBeVisible();
  await expect(voice(`${name} older`)).toBeVisible();
});

test('a voice of a service is used by default for its language until somebody stops it', async ({
  page
}) => {
  const { headers } = await seed(page);
  const services = async () =>
    (await (await page.request.get('/api/v1/services/tts')).json()) as {
      value: { provider_configs?: { id: string }[] };
      revision: number;
    };
  const put = async (url: string, value: unknown, revision: number) => {
    const response = await page.request.put(url, {
      headers: { ...headers, 'If-Match': `"${revision}"` },
      data: { value }
    });
    expect(response.ok(), await response.text()).toBeTruthy();
  };
  const id = `house_voices_${crypto.randomUUID().slice(0, 8)}`;
  const before = await services();
  await put(
    '/api/v1/settings/services.tts',
    {
      ...before.value,
      provider_configs: [
        ...(before.value.provider_configs ?? []),
        {
          id,
          name: 'House voices',
          kind: 'custom',
          adapter: 'openai_compatible',
          api_base: 'http://speech.invalid:9000',
          connection_mode: 'external',
          models: ['plain'],
          default_model: 'plain',
          voices: ['Bernd', 'Anna'],
          default_voice: 'Bernd',
          voice_metadata: {
            Anna: { language: 'de' },
            Bernd: { language: 'de' }
          }
        }
      ]
    },
    before.revision
  );
  const spoken = async (language: string) => {
    const created = await page.request.post('/api/v1/sessions', {
      headers,
      data: {
        name: `Default voice ${crypto.randomUUID()}`,
        workflow_kind: 'audiobook'
      }
    });
    const session = await created.json();
    const url = `/api/v1/sessions/${session.id}/settings/tts`;
    const { revision } = await (await page.request.get(url)).json();
    // No voice of the project's own: the service's default for the language.
    await put(url, { service: id, language, voice: '' }, revision);
    const resolved = await page.request.post(
      `/api/v1/sessions/${session.id}/settings/resolve`,
      { headers, data: { sections: ['tts'] } }
    );
    return (await resolved.json()).value.tts.voice;
  };
  try {
    // The link of the service's card opens its own voices, not mine.
    await page.goto(`/voices?view=prebuilt&service=${id}`);
    await expect(
      page.getByRole('button', { name: 'Voices of House voices', exact: true })
    ).toHaveAttribute('aria-pressed', 'true');
    await page.getByRole('button', { name: 'Anna', exact: true }).click();
    const choice = page.getByRole('button', {
      name: 'Use by default for German',
      exact: true
    });
    await choice.click();
    const stop = page.getByRole('button', {
      name: 'Stop using by default',
      exact: true
    });
    await expect(stop).toBeFocused();
    await expect(
      page.getByText('Default for German', { exact: true })
    ).toBeVisible();
    expect(await spoken('de')).toBe('Anna');
    expect(await spoken('en')).toBe('Bernd');

    await page.reload();
    await page.getByRole('button', { name: 'Anna', exact: true }).click();
    await stop.click();
    await expect(choice).toBeVisible();
    expect(await spoken('de')).toBe('Bernd');
  } finally {
    const now = await services();
    await put(
      '/api/v1/settings/services.tts',
      {
        ...now.value,
        provider_configs: (now.value.provider_configs ?? []).filter(
          (record) => record.id !== id
        )
      },
      now.revision
    );
  }
});
