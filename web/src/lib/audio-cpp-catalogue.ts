import type { SpeechCapabilities } from './speech-support';

/** What a model needed and how fast it was, measured on the reference computer. */
export type Measured = {
  graphics_memory_bytes?: number;
  /** Seconds of speech per second of work on the measured card. */
  graphics_speed?: number;
  /** The same on eight processor threads. */
  processor_speed?: number;
  /** Ordinary memory it took there. */
  processor_memory_bytes?: number;
  /** Languages in which it added or lost words while reading a test passage. */
  misread_languages?: string[];
  /** Set here when a figure was carried over from another version. */
  estimated?: boolean;
};

export type AudioCppModelInfo = {
  id: string;
  catalogue_id?: string;
  provider_id?: string;
  provider_name?: string;
  provider_kind?: string;
  capabilities?: string[];
  entry_role?: 'model' | 'component';
  request_aliases?: string[];
  expressive_capabilities?: SpeechCapabilities;
  request_parameters?: Record<
    string,
    { type?: string; enum?: unknown[]; default?: unknown }
  >;
  label: string;
  family: string;
  family_label?: string;
  category?: string;
  description?: string;
  upstream_status?: string;
  supported_languages?: string[];
  language_note?: string;
  unlisted_languages?: boolean;
  recommended_for?: string;
  reference_audio?: string;
  reference_text?: string;
  estimated_download_bytes?: number;
  measured?: Measured;
  license?: { name?: string; url?: string; commercial_use?: string };
  upstream_features?: Record<string, boolean>;
  pandrator_features?: Record<string, string | string[]>;
  package_availability?: string | { status?: string; reason?: string };
  verified_runtime?: string;
  sources?: string[];
  generation_limits?: {
    default_segment_characters: number;
    policy_max_segment_characters: number;
    input_characters?: number;
    model_input_characters?: number | null;
    input_limit_note?: string;
    input_tokens?: number;
    output_tokens?: number;
    output_seconds?: number;
    runtime_chunk_characters?: number;
    application_runtime_chunk_characters?: number;
    runtime_chunk_note?: string;
    runtime_output_budget?: {
      value?: number;
      fallback_value?: number;
      unit: string;
      source?: string;
    };
    checked_at: string;
    source_urls: string[];
  };
};

export type AudioCppCatalogue = {
  runtime_version: string;
  total: number;
  offset: number;
  next_offset: number | null;
  items: AudioCppModelInfo[];
  families: { id: string; display_name: string; category: string }[];
  providers?: { id: string; name: string; kind: string }[];
  languages?: string[];
};

export const featureLabels: Record<string, string> = {
  prebuilt_voices: 'Pre-built voices',
  voice_cloning: 'Voice cloning',
  voice_design: 'Voice design',
  instructions: 'Natural-language directions',
  instruction_scope: 'Direction scope',
  semantic_context: 'Surrounding text context',
  emotion_control: 'Emotion controls',
  vocal_events: 'Vocal sounds',
  multi_speaker: 'Multiple speakers in one request',
  streaming: 'Streaming',
  speech_editing: 'Speech editing',
  voice_conversion: 'Voice conversion',
  sound_generation: 'Sound effects',
  music_generation: 'Music generation',
  audio_insertion: 'Insert a recording',
  native_multi_speaker: 'Multiple speakers in one request',
  speech_generation: 'Speech generation',
  acoustic_verification: 'Listening validation',
  timing: 'Exact timing'
};

export function readable(value?: string): string {
  const labels: Record<string, string> = {
    not_used: 'Not used',
    required_with_reference: 'Required with a recording',
    not_implemented: 'Not implemented',
    not_tested: 'Not yet tested',
    request_supported: 'Request supported',
    catalogued_only: 'Catalogue only',
    noncommercial: 'Non-commercial',
    permitted_with_attribution: 'Attribution required',
    conditional: 'Subject to licence restrictions',
    unknown: 'Not verified',
    unverified: 'Not verified',
    field: 'Direction field',
    inline: 'Inline controls',
    none: 'Not supported',
    documented: 'Documented'
  };
  if (!value) return 'Not verified';
  return (
    labels[value] ??
    value.replaceAll('_', ' ').replace(/^./, (c) => c.toUpperCase())
  );
}

export function languageName(code: string): string {
  try {
    return new Intl.DisplayNames(['en'], { type: 'language' }).of(code) ?? code;
  } catch {
    return code;
  }
}
