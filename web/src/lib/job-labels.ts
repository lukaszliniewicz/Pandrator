/** What people read for the kinds and states of background jobs. */
const KINDS: Record<string, string> = {
  'audio.preview': 'Audio preview',
  'audio.waveform': 'Waveform',
  'dubbing.correct': 'Correction',
  'dubbing.export': 'Export',
  'dubbing.generate': 'Audio generation',
  'dubbing.transcribe': 'Transcription',
  'dubbing.translate': 'Translation',
  'export.comparison': 'Comparison export',
  'export.create': 'Export',
  'export.variant': 'Export',
  'generation.admit': 'Audio generation',
  'generation.assemble': 'Putting the audio together',
  'generation.repair-existing': 'Timing repair',
  'generation.run': 'Audio generation',
  'maintenance.session_purge': 'Permanent deletion',
  'maintenance.session_purge_preview': 'Check before deletion',
  'media_edit.propose': 'Edit suggestions',
  'media_edit.render': 'Recording edit',
  noop: 'Test job',
  'output.mix_preview': 'Mix preview',
  'outputs.refresh': 'Exports',
  'pdf.apply_edits': 'PDF changes',
  'project.copy.current': 'Project copy',
  'project.exports.bundle': 'ZIP of a project',
  'rvc.convert': 'Voice conversion',
  'rvc.model.upload': 'Voice model upload',
  'session.bundle.export': 'Project bundle export',
  'session.bundle.import': 'Project bundle import',
  'sound.generate': 'Sound generation',
  'sound.mix': 'Sound mix',
  'sound.resolve': 'Sound placement',
  'source.clean': 'Text cleaning',
  'source.cleaning_dispatch.prepare': 'Text cleaning preparation',
  'source.download_url': 'Download',
  'source.reuse': 'Copying a source',
  'speech.performance': 'Performance analysis',
  'speech.prepare': 'Speech plan',
  'subtitle.evidence': 'Subtitle check',
  'text.optimize_tts': 'Speech optimisation',
  'text.prepare': 'Text preparation',
  'training.xtts': 'Voice training',
  'transcription.quick': 'Transcription',
  'translation_project.create': 'New languages',
  'tts.generate': 'Audio generation',
  'tts.preview': 'Voice preview',
  'video.preview': 'Video preview',
  'voice.google_design': 'Voice design',
  'voice.normalize_recording': 'Recording clean-up',
  'voice.publish': 'Voice upload',
  'voice.transcribe': 'Recording transcription',
  'voice.unpublish': 'Voice removal',
  'workflow.continue': 'Several stages in a row'
};

const STATES: Record<string, string> = {
  queued: 'Queued',
  running: 'Running',
  cancel_requested: 'Cancelling',
  succeeded: 'Finished',
  failed: 'Failed',
  canceled: 'Cancelled'
};

export function jobKindLabel(kind: string): string {
  return KINDS[kind] ?? 'Background work';
}

/** The kind inside a sentence: "waiting for audio generation". */
export function jobKindPhrase(kind: string): string {
  const label = jobKindLabel(kind);
  return /^[A-Z]{2}/.test(label)
    ? label
    : label.charAt(0).toLowerCase() + label.slice(1);
}

export function jobStatusLabel(status: string): string {
  return STATES[status] ?? 'Unknown state';
}
