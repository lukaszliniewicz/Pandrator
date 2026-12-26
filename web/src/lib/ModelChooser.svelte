<script lang="ts">
  import AudioCppModelDetails from './AudioCppModelDetails.svelte';
  import type { AudioCppModelInfo } from './audio-cpp-catalogue';
  import {
    CARD_SIZES,
    PURPOSES,
    chooseModels,
    chooserLanguages,
    cautionFor,
    licencePhrase,
    modelRows,
    purposePhrase,
    verdictFor,
    type ChooserPackage,
    type Computer,
    type ModelFilters,
    type ModelRow
  } from './model-chooser';
  import { languageName } from './audio-cpp-catalogue';

  let {
    packages,
    installed = [],
    selected = [],
    detected,
    disabled = false,
    onselect
  }: {
    packages: ChooserPackage[];
    installed?: string[];
    selected?: string[];
    detected: Computer;
    disabled?: boolean;
    /** The whole new selection; a version replaces its sibling. */
    onselect: (ids: string[]) => void;
  } = $props();

  const FIRST_ROWS = 12;
  let filters = $state<ModelFilters>({
    purpose: 'voices',
    language: '',
    runs: 'slow',
    commercial: false,
    search: ''
  });
  let memory = $state('');
  let showEvery = $state(false);
  let versions = $state<Record<string, string>>({});

  const computer = $derived<Computer>(
    memory === ''
      ? detected
      : {
          ...detected,
          graphicsBytes: Number(memory) * 1024 ** 3,
          processorOnly: false
        }
  );
  const rows = $derived(modelRows(packages));
  const languages = $derived(chooserLanguages(rows, navigator.languages));
  const keep = $derived(new Set([...installed, ...selected]));
  // A row keeps its place when another version of it is looked at: the list
  // is of models, and one that left under the pointer would be hard to follow.
  const result = $derived(chooseModels(rows, filters, computer, keep));
  const shown = $derived(
    showEvery
      ? result.rows
      : result.rows.filter(
          (item, index) => index < FIRST_ROWS || keep.has(item.version.id)
        )
  );
  const size = (bytes: number) =>
    bytes >= 1024 ** 3
      ? `${(bytes / 1024 ** 3).toFixed(1)} GB`
      : `${Math.round(bytes / 1024 ** 2)} MB`;
  const versionOf = (row: ModelRow, offered: string) =>
    row.versions.find((item) => selected.includes(item.id)) ??
    row.versions.find((item) => item.id === versions[row.id]) ??
    row.versions.find((item) => installed.includes(item.id)) ??
    row.versions.find((item) => item.id === offered) ??
    row.versions[0];
  const info = (id: string) =>
    packages.find((item) => item.id === id)?.model_info as
      AudioCppModelInfo | undefined;

  function select(row: ModelRow, id: string, on: boolean) {
    const siblings = new Set(row.versions.map((item) => item.id));
    const others = selected.filter((item) => !siblings.has(item));
    onselect(on ? [...others, id] : others);
  }

  function changeVersion(row: ModelRow, current: string, next: string) {
    versions = { ...versions, [row.id]: next };
    if (selected.includes(current)) select(row, next, true);
  }
</script>

<div class="mt-3 grid grid-cols-2 items-end gap-3 text-xs lg:grid-cols-4">
  <label class="font-semibold"
    >I want
    <select class="field" bind:value={filters.purpose}>
      {#each PURPOSES as option (option.id)}<option value={option.id}
          >{option.label}</option
        >{/each}
    </select>
  </label>
  <label class="font-semibold"
    >Language
    <select class="field" bind:value={filters.language}>
      <option value="">Any language</option>
      {#each languages as option (option.code)}<option value={option.code}
          >{option.label}</option
        >{/each}
    </select>
  </label>
  <label class="font-semibold"
    >On this computer
    <select class="field" bind:value={filters.runs}>
      <option value="well">Runs well</option>
      <option value="slow">Runs, even slowly</option>
      <option value="all">All models</option>
    </select>
  </label>
  <label class="font-semibold"
    >Graphics memory
    <select class="field" bind:value={memory}>
      <option value="">As detected</option>
      <option value="0">No graphics card</option>
      {#each CARD_SIZES.filter((gb) => gb <= 24) as gb (gb)}<option
          value={String(gb)}>{gb} GB{gb === 24 ? ' or more' : ''}</option
        >{/each}
    </select>
  </label>
  <label class="col-span-2 font-semibold lg:col-span-3"
    >Search all models
    <input
      class="field"
      type="search"
      bind:value={filters.search}
      placeholder="Name, language, licence, music…"
    />
  </label>
  <label class="col-span-2 flex items-center gap-2 pb-2 lg:col-span-1"
    ><input type="checkbox" bind:checked={filters.commercial} /> I will sell the result</label
  >
</div>
<p class="muted mt-3 text-xs" aria-live="polite">
  {result.rows.length}
  {result.rows.length === 1 ? 'model' : 'models'}{detected.graphicsName
    ? ` for this computer (${detected.graphicsName})`
    : ''}.
  {#if result.hidden.slow || result.hidden.card}
    <button
      type="button"
      class="font-semibold text-[var(--accent)]"
      onclick={() => (filters.runs = 'all')}
      >Also show {result.hidden.slow + result.hidden.card} that would be slow or need
      a larger card</button
    >
  {/if}
</p>
<ul class="mt-2 divide-y divide-[var(--line)] border-y border-[var(--line)]">
  {#each shown as { row, version } (row.id)}
    {@const chosen = versionOf(row, version.id)}
    {@const verdict = verdictFor(chosen.measured, computer)}
    {@const caution = cautionFor(chosen.measured, filters.language)}
    {@const present = row.versions.some((item) => installed.includes(item.id))}
    {@const wanted = row.versions.some((item) => selected.includes(item.id))}
    {@const details = info(chosen.id)}
    <li class="grid gap-x-4 gap-y-1 py-3 text-xs lg:grid-cols-[1.3fr_1fr_4rem]">
      <label class="flex min-w-0 items-start gap-3">
        <input
          type="checkbox"
          class="mt-0.5"
          checked={wanted}
          {disabled}
          onchange={(event) =>
            select(row, chosen.id, event.currentTarget.checked)}
        />
        <span class="min-w-0">
          <span class="text-sm font-semibold">{row.name}</span>
          {#if present || wanted}<span
              class="ml-2"
              class:text-[var(--success)]={wanted}
              class:text-[var(--warning)]={!wanted}
              >{present
                ? wanted
                  ? 'Installed'
                  : 'Will be removed'
                : 'Selected'}</span
            >{/if}
          <span class="muted mt-0.5 block"
            >{[
              purposePhrase(row),
              row.languages.length > 3
                ? `${row.languages.length} languages`
                : row.languages.map(languageName).join(', '),
              licencePhrase(row.licence)
            ]
              .filter(Boolean)
              .join(' · ')}</span
          >
        </span>
      </label>
      <div class="min-w-0 pl-7 lg:pl-0">
        <strong
          class="font-semibold"
          class:text-[var(--success)]={verdict.level === 'well'}
          class:text-[var(--warning)]={verdict.level === 'slow' ||
            verdict.level === 'card'}
          class:muted={verdict.level === 'unmeasured'}>{verdict.text}</strong
        >
        <span class="muted block">{verdict.detail}</span>
        {#if caution}<span class="block text-[var(--warning)]">{caution}</span
          >{/if}
      </div>
      <span class="muted pl-7 lg:pl-0 lg:text-right"
        >{chosen.bytes ? size(chosen.bytes) : ''}</span
      >
      <details class="pl-7 lg:col-span-3">
        <summary class="cursor-pointer text-[var(--accent)]">Details</summary>
        <div class="mt-2 space-y-2 leading-relaxed">
          {#if row.recommendedFor}<p>
              Recommended for: {row.recommendedFor}
            </p>{/if}
          {#if row.description}<p>{row.description}</p>{/if}
          {#if row.versions.length > 1}<label class="block max-w-md"
              >Version
              <select
                class="field"
                value={chosen.id}
                {disabled}
                onchange={(event) =>
                  changeVersion(row, chosen.id, event.currentTarget.value)}
              >
                {#each row.versions as item (item.id)}<option value={item.id}
                    >{[
                      item.label || item.id,
                      item.bytes ? size(item.bytes) : ''
                    ]
                      .filter(Boolean)
                      .join(' · ')}</option
                  >{/each}
              </select>
            </label>{/if}
          <p>
            Licence:
            {#if row.licenceUrl}<a
                href={row.licenceUrl}
                target="_blank"
                rel="noreferrer"
                class="underline underline-offset-2"
                >{row.licenceName || 'read it'}</a
              >{:else}{row.licenceName || 'not stated'}{/if}
          </p>
          {#if details}<AudioCppModelDetails model={details} />{/if}
          <p class="muted break-all">{chosen.id}</p>
        </div>
      </details>
    </li>
  {/each}
</ul>
{#if shown.length < result.rows.length}<button
    type="button"
    class="btn btn-sm btn-secondary mt-3"
    onclick={() => (showEvery = true)}
    >Show {result.rows.length - shown.length} more</button
  >{/if}

<style>
  .field {
    display: block;
    width: 100%;
    margin-top: 0.25rem;
    border: 1px solid var(--line);
    border-radius: 0.65rem;
    background: var(--paper);
    color: var(--ink);
    padding: 0.55rem 0.65rem;
    font-weight: 400;
  }
</style>
