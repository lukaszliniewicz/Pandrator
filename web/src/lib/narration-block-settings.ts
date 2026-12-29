import { settingLabel } from './settings-fields';

/** The names a person knows for what decides how a text is cut into blocks. */
const LABELS: Record<string, string> = {
  audiobook_chunking: 'How the block length is chosen',
  audiobook_dialogue_flow: 'Dialogue flow',
  audiobook_dialogue_merge_allowed: 'Several voices',
  audiobook_preparation: 'Kind of project',
  clause_pause_ratio: 'Clause pause',
  clause_silence_ms: 'Clause pause',
  enable_nemo_normalization: 'Numbers and symbols as words',
  enable_sentence_appending: 'Joining short sentences',
  language: 'Language',
  max_segment_tokenizer_bytes: 'Block length',
  max_segment_words: 'Block length',
  max_sentence_length: 'Block length',
  normalize_all_caps: 'Words in capitals',
  paragraph_silence_ms: 'Paragraph pause',
  segment_policy_version: 'The rules of this version of Pandrator',
  sentence_silence_ms: 'Sentence pause',
  speech_block_continuation_threshold_ms: 'Joining subtitles',
  speech_block_max_chars: 'Block length',
  speech_block_max_internal_gap_ms: 'Joining subtitles',
  speech_block_merge_threshold: 'Joining subtitles',
  speech_block_min_chars: 'Block length'
};

export function blockSettingLabel(key: string): string {
  return LABELS[key] ?? settingLabel(key);
}

/** The settings that differ, each named once, as part of a sentence. */
export function changedBlockSettings(keys: string[]): string {
  return [
    ...new Set(
      keys.map((key) => {
        const label = blockSettingLabel(key);
        return label.charAt(0).toLowerCase() + label.slice(1);
      })
    )
  ].join(', ');
}
