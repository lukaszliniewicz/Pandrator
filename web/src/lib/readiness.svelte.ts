import { apiJson } from './api';
import type { components } from './api.generated';
import { appState } from './app-state.svelte';
import { ResourceState } from './resource-state.svelte';

export type SetupReadiness = components['schemas']['SetupReadiness'];
export type ReadinessKind = 'speech' | 'transcription' | 'language_model';

/**
 * Who can read, transcribe and answer as a language model. The server decides;
 * every page that speaks about it reads this.
 */
class Readiness {
  private resource = new ResourceState<SetupReadiness | null>(null);
  private scope = '';

  get value() {
    return this.resource.value;
  }

  get failed() {
    return this.resource.status === 'failed';
  }

  async refresh() {
    const workspaceId = appState.collaborationEnabled
      ? appState.activeWorkspaceId
      : '';
    const scope = `${appState.identityKey}:${workspaceId}`;
    if (scope !== this.scope) {
      this.scope = scope;
      this.resource.reset(null);
    }
    const query = workspaceId
      ? `?workspace_id=${encodeURIComponent(workspaceId)}`
      : '';
    // The last answer stays when a later one fails.
    await this.resource
      .load(() => apiJson<SetupReadiness>(`/api/v1/readiness${query}`), {
        force: true
      })
      .catch(() => {});
  }

  /** Keep asking while a slow Manager has not answered. Returns the way to stop. */
  watch(): () => void {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let active = true;
    const ask = async (left: number) => {
      await this.refresh();
      if (active && left && this.value?.speech.state === 'unknown')
        timer = setTimeout(() => void ask(left - 1), 5000);
    };
    void ask(24);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }
}

export const readiness = new Readiness();
