<script lang="ts">
  import type { RuntimeCapabilities } from './api-models';
  import { sttLanguageProblem } from './stt-language-policy';
  import { Plus, Trash2 } from '@lucide/svelte';
  import {
    isMultiline,
    modelDecides,
    numberPresentation,
    optionsFor,
    settingLabel
  } from './settings-fields';
  import OwnerChoice from './OwnerChoice.svelte';
  import { ownerChooses } from './owner-choices';
  import ParameterLabel from './ParameterLabel.svelte';

  type SettingValue = unknown;

  let {
    section,
    keyName,
    value,
    onchange,
    compact = false,
    sttCapabilities,
    sourceLanguage,
    unsetLabel
  }: {
    section: string;
    keyName: string;
    value: SettingValue;
    onchange: (value: SettingValue) => void;
    compact?: boolean;
    sttCapabilities?: RuntimeCapabilities;
    sourceLanguage?: unknown;
    /** What holds while nothing is chosen, as the first choice of a list. */
    unsetLabel?: string;
  } = $props();
  let newKey = $state('');
  const componentId = $props.id();
  const controlId = `setting-${componentId}`;
  let rangeValue = $derived(Number(value ?? 0));
  const choices = $derived(optionsFor(section, keyName));
  const numberMeta = $derived(numberPresentation(keyName));
  // These can go back to the model's own choice, so empty is an answer.
  const undecided = $derived(modelDecides(section, keyName));
  const objectEntries = $derived(
    Object.entries(
      value && typeof value === 'object' && !Array.isArray(value) ? value : {}
    )
  );

  function objectValue(): Record<string, unknown> {
    return value && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {};
  }
  function cast(raw: string) {
    if (typeof value === 'number') return Number(raw);
    return raw;
  }

  function setObject(key: string, next: string) {
    const current = { ...objectValue() };
    const prior = current[key];
    current[key] = typeof prior === 'number' ? Number(next) : next;
    onchange(current);
  }

  function removeObject(key: string) {
    const current = { ...objectValue() };
    delete current[key];
    onchange(current);
  }

  function addObject() {
    const key = newKey.trim();
    if (!key || Object.prototype.hasOwnProperty.call(objectValue(), key))
      return;
    onchange({ ...objectValue(), [key]: 0 });
    newKey = '';
  }
</script>

<OwnerChoice when={ownerChooses(keyName)}>
  <div class:text-xs={compact} class="block text-sm font-semibold">
    <ParameterLabel
      {section}
      name={keyName}
      label={settingLabel(keyName)}
      controlId={value && typeof value === 'object' ? undefined : controlId}
      {compact}
    />
    {#if undecided === 'boolean'}
      <select
        id={controlId}
        class="input mt-1.5 w-full"
        value={typeof value === 'boolean' ? String(value) : ''}
        onchange={(event) =>
          onchange(
            event.currentTarget.value === ''
              ? null
              : event.currentTarget.value === 'true'
          )}
        ><option value="">As XTTS does</option><option value="true"
          >Enabled</option
        ><option value="false">Disabled</option></select
      >
    {:else if undecided === 'number'}
      <input
        id={controlId}
        class="input mt-1.5 w-full"
        type="number"
        value={typeof value === 'number' ? value : ''}
        placeholder="As XTTS does"
        min={numberMeta.min}
        max={numberMeta.max}
        step={numberMeta.step ?? 'any'}
        oninput={(event) => {
          // A lone minus sign or point reads as empty as well.
          if (event.currentTarget.value !== '')
            onchange(event.currentTarget.valueAsNumber);
          else if (!event.currentTarget.validity.badInput) onchange(null);
        }}
      />
    {:else if typeof value === 'boolean'}
      <span class="input boolean-field mt-1.5 flex w-full items-center gap-2"
        ><input
          id={controlId}
          type="checkbox"
          checked={value}
          onchange={(event) => onchange(event.currentTarget.checked)}
          class="accent-[var(--accent)]"
        /><span class="font-normal">{value ? 'Enabled' : 'Disabled'}</span
        ></span
      >
    {:else if choices}
      <select
        id={controlId}
        class="input mt-1.5 w-full"
        value={value ?? ''}
        onchange={(event) => onchange(cast(event.currentTarget.value))}
      >
        {#if value && !choices.some((item) => String(item.value) === String(value))}<option
            {value}>{value}</option
          >{/if}
        {#if unsetLabel}<option value="">{unsetLabel}</option>{/if}
        {#each choices as item}<option
            value={item.value}
            disabled={keyName === 'stt_engine' &&
              Boolean(
                sttLanguageProblem(
                  sttCapabilities,
                  String(item.value),
                  sourceLanguage
                )
              )}
            >{item.label}{keyName === 'stt_engine' &&
            sttLanguageProblem(
              sttCapabilities,
              String(item.value),
              sourceLanguage
            )
              ? ' · unsupported language'
              : ''}</option
          >{/each}
      </select>
    {:else if typeof value === 'number' && numberMeta.range}
      <span class="input range-field mt-1.5 w-full"
        ><input
          id={controlId}
          type="range"
          bind:value={rangeValue}
          min={numberMeta.min}
          max={numberMeta.max}
          step={numberMeta.step}
          oninput={() => onchange(Number(rangeValue))}
        /><output>{value}{numberMeta.suffix ?? ''}</output></span
      >
    {:else if typeof value === 'number'}
      <input
        id={controlId}
        class="input mt-1.5 w-full"
        type="number"
        {value}
        min={numberMeta.min}
        max={numberMeta.max}
        step={numberMeta.step ?? 'any'}
        oninput={(event) => {
          // A lone minus sign reads as empty; taking it as 0 would erase it.
          if (event.currentTarget.value !== '')
            onchange(Number(event.currentTarget.value));
        }}
        onchange={(event) => {
          if (event.currentTarget.value === '')
            event.currentTarget.value = String(value);
        }}
      />
    {:else if value && typeof value === 'object'}
      <span class="input mt-1.5 block w-full space-y-2">
        {#each objectEntries as [key, item]}
          <span class="object-row"
            ><span class="min-w-0 text-xs font-semibold"
              ><ParameterLabel
                {section}
                name={key}
                label={settingLabel(key)}
                compact
              /></span
            ><input
              aria-label={settingLabel(key)}
              value={String(item ?? '')}
              oninput={(event) => setObject(key, event.currentTarget.value)}
              class="input input-sm w-full"
            /><button
              type="button"
              onclick={() => removeObject(key)}
              class="btn btn-icon btn-quiet"
              aria-label={`Remove ${settingLabel(key)}`}
              ><Trash2 size={13} /></button
            ></span
          >
        {/each}
        <span class="flex gap-2"
          ><input
            bind:value={newKey}
            placeholder="Add named value"
            class="input input-sm min-w-0 flex-1"
          /><button
            type="button"
            onclick={addObject}
            class="btn btn-sm btn-secondary"><Plus size={13} /> Add</button
          ></span
        >
      </span>
    {:else if isMultiline(keyName)}
      <textarea
        id={controlId}
        class="input mt-1.5 w-full min-h-24 resize-y"
        value={String(value ?? '')}
        oninput={(event) => onchange(event.currentTarget.value)}></textarea>
    {:else}
      <input
        id={controlId}
        class="input mt-1.5 w-full"
        value={String(value ?? '')}
        oninput={(event) => onchange(event.currentTarget.value)}
      />
    {/if}
  </div>
</OwnerChoice>

<style>
  .boolean-field,
  .range-field {
    height: 2.75rem;
  }
  .range-field {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 0.65rem;
  }
  .range-field input {
    min-width: 0;
    width: 100%;
    accent-color: var(--accent);
  }
  .range-field output {
    min-width: 2.8rem;
    text-align: right;
    font-variant-numeric: tabular-nums;
    font-size: 0.8125rem;
    font-weight: 700;
  }
  .object-row {
    display: grid;
    grid-template-columns: minmax(6rem, 0.7fr) minmax(0, 1fr) auto;
    align-items: center;
    gap: 0.5rem;
  }
  @media (max-width: 480px) {
    .object-row {
      grid-template-columns: minmax(0, 1fr) auto;
    }
    .object-row > span {
      grid-column: 1/-1;
    }
    .object-row input {
      grid-column: 1;
    }
    .object-row button {
      grid-column: 2;
    }
  }
</style>
