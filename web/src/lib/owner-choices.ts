import { activeProjectLink } from './project-link-context';

// The server refuses these by the same rule (pandrator/web/settings/project_choices.py).
const SERVICE_OR_MODEL =
  /(?:^|_)(?:service|service_id|provider|provider_id|engine|backend|endpoint|adapter|model|model_name|model_id|quantization)$/;
const NO_SERVICE = new Set([
  'stt_compute_backend',
  'compute_backend',
  'audio_cpp_backend',
  'book_alignment_engine'
]);

/** Whether somebody with a project link is looking, who works with the owner's choices. */
export function guestInProject() {
  return activeProjectLink() !== null;
}

/** Whether a setting names a service or a model, which the owner of a project chooses. */
export function ownerChooses(key: string) {
  return SERVICE_OR_MODEL.test(key) && !NO_SERVICE.has(key);
}
