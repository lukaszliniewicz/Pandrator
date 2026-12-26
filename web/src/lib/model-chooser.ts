/**
 * Which local model suits a person and their computer.
 *
 * Pure helpers shared by Pandrator Manager's page and the web app, so both
 * say the same about a model. The figures come from measurements that ship
 * with the catalogue (`model_info.measured`); a model without a measurement
 * is called "not measured", never judged by its size.
 */

import { languageName, type Measured } from './audio-cpp-catalogue';

const GIB = 1024 ** 3;
/** Common graphics memory sizes, to name the card a model needs. */
export const CARD_SIZES = [4, 6, 8, 12, 16, 24, 32, 48];
/** Graphics memory that the desktop and other programs use. */
const DESKTOP_BYTES = GIB;
/** Ordinary memory that the system and other programs use. */
const SYSTEM_BYTES = 2 * GIB;

export type ChooserPackage = {
  id: string;
  label?: string;
  description?: string;
  capabilities?: string[];
  estimated_download_bytes?: number | null;
  model_info?: {
    category?: string;
    family?: string;
    family_label?: string;
    precision?: string;
    capabilities?: string[];
    supported_languages?: string[];
    recommended_for?: string;
    license?: { name?: string; url?: string; commercial_use?: string };
    measured?: Measured;
    [key: string]: unknown;
  };
};

/** `graphicsBytes`: 0 for no card of its own, null when it is not known. */
export type Computer = {
  graphicsName?: string;
  graphicsBytes: number | null;
  /** The models work on the processor, whatever card is there. */
  processorOnly?: boolean;
  processorThreads?: number;
  /** Ordinary memory, for work on the processor; null when it is not known. */
  memoryBytes?: number | null;
};

type VerdictLevel = 'well' | 'slow' | 'unmeasured' | 'card';
export type Verdict = {
  level: VerdictLevel;
  /** The verdict in words, first thing after the name. */
  text: string;
  /** The measured figure behind it. */
  detail: string;
};

type ModelVersion = {
  id: string;
  label: string;
  bytes: number;
  measured?: Measured;
};

export type ModelRow = {
  id: string;
  name: string;
  family: string;
  description: string;
  recommendedFor: string;
  capabilities: string[];
  category: string;
  languages: string[];
  licence: string;
  licenceName: string;
  licenceUrl: string;
  versions: ModelVersion[];
  searchText: string;
};

export type Purpose = '' | 'voices' | 'clone' | 'design' | 'music' | 'text';
export type ModelFilters = {
  purpose: Purpose;
  language: string;
  runs: 'well' | 'slow' | 'all';
  commercial: boolean;
  search: string;
};

/** `phrase` completes "12 models …" and "1 model …". */
export const PURPOSES: Array<{ id: Purpose; label: string; phrase: string }> = [
  { id: '', label: 'Everything', phrase: '' },
  {
    id: 'voices',
    label: 'Ready-made voices',
    phrase: 'with ready-made voices'
  },
  { id: 'clone', label: 'To clone a voice', phrase: 'for cloning a voice' },
  { id: 'design', label: 'To design a voice', phrase: 'for designing a voice' },
  { id: 'music', label: 'Music and sound', phrase: 'for music and sound' },
  { id: 'text', label: 'Transcription', phrase: 'for transcription' }
];

const PRECISION =
  /_(q\d_[0-9k](?:_[a-z])?|q\ddit|q\d|bf16|f16|f32|orig|gguf|safetensors|ptq)(?=_|$)/g;

const VERSION_LABELS: Array<[RegExp, string]> = [
  [/_q8/, 'Standard (Q8)'],
  [/_q[2-6]/, 'Smaller'],
  [/_(bf16|f16)/, 'Half precision'],
  [/_(f32|orig|safetensors)/, 'Full precision']
];

function versionLabel(id: string): string {
  const smaller = id.match(/_q([2-6])/);
  if (smaller) return `Smaller (Q${smaller[1]})`;
  return VERSION_LABELS.find(([pattern]) => pattern.test(id))?.[1] ?? '';
}

function displayName(label: string): string {
  const name = label
    .replace(/\s+(GGUF|safetensors)\b/gi, '')
    .replace(/\s+(Q\d_[0-9K](_[A-Z])?|Q\d|BF16|F16|F32|12Hz|original)\b/gi, '')
    .replace(/\s*\(\s*\)/g, '')
    .trim();
  return name || label;
}

const COMMERCIAL_USE: Record<string, string> = {
  permitted: 'May be sold',
  permitted_with_attribution: 'May be sold, name the authors',
  conditional: 'Conditions apply',
  noncommercial: 'Not for sale'
};

/** One phrase for what the licence says about selling the result. */
export function licencePhrase(commercialUse: string): string {
  return COMMERCIAL_USE[commercialUse] ?? 'Licence unclear';
}

/** What a model does with voices, or what else it is for. */
export function purposePhrase(row: ModelRow): string {
  const can = new Set(row.capabilities);
  if (row.category === 'asr') return 'Transcription';
  if (can.has('music_generation')) return 'Music';
  if (can.has('sound_generation')) return 'Sound effects';
  if (can.has('voice_design'))
    return can.has('voice_cloning')
      ? 'Designed or cloned voices'
      : 'Voices from a description';
  if (can.has('prebuilt_voices'))
    return can.has('voice_cloning')
      ? 'Ready-made and cloned voices'
      : 'Ready-made voices';
  if (can.has('voice_cloning')) return 'Cloned voices';
  return 'Audio tools';
}

function serves(row: ModelRow, purpose: Purpose): boolean {
  const can = (capability: string) => row.capabilities.includes(capability);
  if (purpose === 'text') return row.category === 'asr';
  if (purpose === 'music')
    return can('music_generation') || can('sound_generation');
  if (purpose === 'voices') return can('prebuilt_voices');
  if (purpose === 'clone') return can('voice_cloning');
  if (purpose === 'design') return can('voice_design');
  return true;
}

/** Words people type that the catalogue's own data does not contain. */
const PURPOSE_WORDS: Record<string, string> = {
  prebuilt_voices: 'ready-made preset voices narration audiobook',
  voice_cloning: 'clone cloning own voice reference',
  voice_design: 'design describe voice',
  music_generation: 'music song singing',
  sound_generation: 'sound effects noise foley',
  emotion_control: 'emotion feeling',
  instructions: 'instructions direction'
};

const baseLanguage = (code: string) => code.toLowerCase().split(/[-_]/)[0];

/** One row per model; its packages become versions of it. */
export function modelRows(packages: ChooserPackage[]): ModelRow[] {
  const rows = new Map<string, ModelRow>();
  for (const item of packages) {
    const info = item.model_info ?? {};
    const id = item.id.replace(PRECISION, '');
    let row = rows.get(id);
    if (!row) {
      const licence = info.license ?? {};
      const languages = [
        ...new Set((info.supported_languages ?? []).map(baseLanguage))
      ];
      const capabilities = item.capabilities ?? info.capabilities ?? [];
      const category = info.category ?? '';
      row = {
        id,
        name: displayName(item.label ?? item.id),
        family: info.family_label ?? '',
        description: item.description ?? '',
        recommendedFor: info.recommended_for ?? '',
        capabilities,
        category,
        languages,
        licence: licence.commercial_use ?? 'unknown',
        licenceName: licence.name ?? '',
        licenceUrl: licence.url ?? '',
        versions: [],
        searchText: [
          item.label,
          info.family_label,
          item.description,
          info.recommended_for,
          licence.name,
          licencePhrase(licence.commercial_use ?? ''),
          category === 'asr' ? 'transcription speech to text recognition' : '',
          ...capabilities.map((name) => PURPOSE_WORDS[name] ?? ''),
          ...languages,
          ...languages.map((code) => languageName(code))
        ]
          .join(' ')
          .toLowerCase()
      };
      rows.set(id, row);
    }
    row.recommendedFor ||= info.recommended_for ?? '';
    row.searchText += ` ${item.id.toLowerCase()}`;
    row.versions.push({
      id: item.id,
      label: versionLabel(item.id),
      bytes: item.estimated_download_bytes ?? 0,
      measured: info.measured
    });
  }
  for (const row of rows.values()) carryMeasurements(row);
  return [...rows.values()];
}

/**
 * Another version of a measured model needs about as much more memory as its
 * file is larger, and works at a similar speed.
 */
function carryMeasurements(row: ModelRow): void {
  const known = row.versions.find((version) => version.measured);
  if (!known?.measured) return;
  for (const version of row.versions) {
    if (version.measured) continue;
    const carried = (memory: number | undefined) =>
      memory && known.bytes && version.bytes
        ? Math.max(memory + version.bytes - known.bytes, version.bytes)
        : undefined;
    version.measured = {
      ...known.measured,
      graphics_memory_bytes: carried(known.measured.graphics_memory_bytes),
      processor_memory_bytes: carried(known.measured.processor_memory_bytes),
      estimated: true
    };
  }
}

/** The smallest common card that holds a model beside the desktop. */
function cardNeeded(measured: Measured | undefined): number | null {
  const bytes = measured?.graphics_memory_bytes;
  if (!bytes) return null;
  const spare = bytes + DESKTOP_BYTES;
  return (
    CARD_SIZES.find((size) => size * GIB >= spare) ??
    CARD_SIZES[CARD_SIZES.length - 1]
  );
}

/**
 * Speeds were measured on a fast card. Smaller cards are slower as a rule:
 * about three times from 8 GB, five times below. This only decides between
 * "well" and "slowly"; the figure people read is always the measured one.
 */
function cardFactor(bytes: number): number {
  if (bytes >= 20 * GIB) return 1;
  return bytes >= 7.5 * GIB ? 3 : 5;
}

const rounded = (value: number) =>
  value >= 10 ? String(Math.round(value)) : String(Math.round(value * 10) / 10);

function duration(speed: number): string {
  const minutes = 60 / speed;
  if (minutes < 1.5) return 'about a minute';
  if (minutes < 90) return `about ${Math.round(minutes)} minutes`;
  return `about ${rounded(minutes / 60)} hours`;
}

const gigabytes = (bytes: number) => `${rounded(bytes / GIB)} GB`;

export function verdictFor(
  measured: Measured | undefined,
  computer: Computer,
  card = 'NVIDIA GeForce RTX 3090'
): Verdict {
  const memory = measured?.graphics_memory_bytes;
  const onCard = measured?.graphics_speed;
  const onProcessor = measured?.processor_speed;
  if (!measured || (!memory && !onProcessor))
    return { level: 'unmeasured', text: 'Not measured yet', detail: '' };

  const about = measured.estimated ? 'about ' : '';
  const threads = Math.min(1, (computer.processorThreads || 8) / 8);
  const processorDetail = onProcessor
    ? `An hour of audio takes ${duration(onProcessor)} on 8 processor threads`
    : '';
  const ordinary = measured.processor_memory_bytes ?? 0;
  const installed = computer.memoryBytes ?? 0;
  const tooLittle = Boolean(
    ordinary && installed && installed * 1.03 < ordinary + SYSTEM_BYTES
  );
  const processorSpeed = onProcessor && !tooLittle ? onProcessor * threads : 0;
  if (processorSpeed >= 1)
    return {
      level: 'well',
      text: 'Runs well here, no graphics card needed',
      detail: processorDetail
    };

  const own = computer.processorOnly ? 0 : (computer.graphicsBytes ?? 0);
  // Card makers count in round numbers and drivers report a little less.
  const fits = Boolean(memory && own * 1.03 >= memory + DESKTOP_BYTES);
  if (fits && memory) {
    const speed = onCard ? onCard / cardFactor(own) : 0;
    const uses = `uses ${about}${gigabytes(memory)} of your ${gigabytes(own)}`;
    const said = onCard
      ? `${about}${rounded(onCard)} times as fast as speech on an ${card.replace('NVIDIA GeForce ', '')}; ${uses}`
      : uses;
    const detail = said.charAt(0).toUpperCase() + said.slice(1);
    return speed >= 1.5
      ? { level: 'well', text: 'Runs well here', detail }
      : { level: 'slow', text: 'Should run, slowly', detail };
  }
  if (processorSpeed >= 0.1)
    return {
      level: 'slow',
      text: 'Should run, slowly',
      detail: processorDetail
    };
  const needed = cardNeeded(measured);
  const yours = computer.processorOnly
    ? 'Models work on the processor here'
    : computer.graphicsBytes === null
      ? 'The memory of your graphics card is not known'
      : own
        ? `Yours has ${gigabytes(own)}`
        : 'No separate graphics card found';
  return {
    level: 'card',
    text: needed
      ? `Needs a graphics card with ${needed} GB`
      : tooLittle
        ? 'Needs more memory'
        : 'Too slow without a graphics card',
    detail: tooLittle
      ? `${yours}. Without one it takes ${about}${gigabytes(ordinary)} of ordinary memory, and this computer has ${gigabytes(installed)}`
      : // The larger models were not tried on a processor.
        onProcessor
        ? yours
        : `${yours}. Not measured without one`
  };
}

/**
 * What a test recording got wrong, for the language chosen or for all of them.
 * A model can be fast and small and still not read what is written.
 */
export function cautionFor(
  measured: Measured | undefined,
  language = ''
): string {
  const misread = measured?.misread_languages ?? [];
  if (language)
    return misread.includes(baseLanguage(language))
      ? `Added or lost words in a test recording in ${languageName(baseLanguage(language))}`
      : '';
  if (!misread.length) return '';
  const names = misread.map((code) => languageName(code));
  const last = names.pop();
  return `Added or lost words in test recordings in ${names.length ? `${names.join(', ')} and ${last}` : last}`;
}

const LEVELS: VerdictLevel[] = ['well', 'slow', 'unmeasured', 'card'];

/** The version to offer: the best that runs well, by preference Q8. */
function versionFor(row: ModelRow, computer: Computer): ModelVersion {
  const preference = (version: ModelVersion) =>
    LEVELS.indexOf(verdictFor(version.measured, computer).level) * 10 +
    (/_q8/.test(version.id) ? 0 : version.measured?.estimated ? 2 : 1);
  return [...row.versions].sort(
    (a, b) => preference(a) - preference(b) || a.bytes - b.bytes
  )[0];
}

/** Without the filter for the computer: used to say what it hides. */
function suits(row: ModelRow, filters: ModelFilters): boolean {
  const words = filters.search.toLowerCase().split(/\s+/).filter(Boolean);
  return (
    serves(row, filters.purpose) &&
    (!filters.language ||
      row.languages.includes(baseLanguage(filters.language))) &&
    (!filters.commercial || row.licence.startsWith('permitted')) &&
    words.every((word) => row.searchText.includes(word))
  );
}

export type ChosenModels = {
  rows: Array<{
    row: ModelRow;
    version: ModelVersion;
    verdict: Verdict;
    caution: string;
  }>;
  /** Models that fit everything except the computer. */
  hidden: { slow: number; card: number };
};

/**
 * The list a person sees: what runs well first, then what read a test
 * passage correctly, what is recommended, and the smaller download. A search always looks at every model, so nobody
 * is told that a model does not exist because it needs a larger card.
 */
export function chooseModels(
  rows: ModelRow[],
  filters: ModelFilters,
  computer: Computer,
  keep: ReadonlySet<string> = new Set()
): ChosenModels {
  const hidden = { slow: 0, card: 0 };
  const chosen: ChosenModels['rows'] = [];
  for (const row of rows) {
    const kept = row.versions.find((version) => keep.has(version.id));
    if (!kept && !suits(row, filters)) continue;
    const version = kept ?? versionFor(row, computer);
    const verdict = verdictFor(version.measured, computer);
    const shown =
      Boolean(kept) ||
      filters.runs === 'all' ||
      Boolean(filters.search.trim()) ||
      verdict.level === 'well' ||
      (filters.runs === 'slow' && verdict.level !== 'card');
    const caution = cautionFor(version.measured, filters.language);
    if (shown) chosen.push({ row, version, verdict, caution });
    else hidden[verdict.level === 'card' ? 'card' : 'slow'] += 1;
  }
  chosen.sort(
    (a, b) =>
      LEVELS.indexOf(a.verdict.level) - LEVELS.indexOf(b.verdict.level) ||
      Number(Boolean(a.caution)) - Number(Boolean(b.caution)) ||
      Number(!a.row.recommendedFor) - Number(!b.row.recommendedFor) ||
      a.version.bytes - b.version.bytes ||
      a.row.name.localeCompare(b.row.name)
  );
  return { rows: chosen, hidden };
}

/** The languages of all models, the reader's own languages first. */
export function chooserLanguages(
  rows: ModelRow[],
  preferred: readonly string[] = []
): Array<{ code: string; label: string }> {
  const first = [...new Set(preferred.map(baseLanguage))];
  const rank = (code: string) => {
    const index = first.indexOf(code);
    return index < 0 ? first.length : index;
  };
  return [...new Set(rows.flatMap((row) => row.languages))]
    .map((code) => ({ code, label: languageName(code) }))
    .sort(
      (a, b) =>
        rank(a.code) - rank(b.code) || a.label.localeCompare(b.label, 'en')
    );
}
