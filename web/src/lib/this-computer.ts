/** What the server reported about its computer, for model verdicts. */

import type { RuntimeCapabilities } from './api-models';
import type { Computer } from './model-chooser';

/** The card with the most memory of its own; an integrated one does not count. */
export function computerFrom(
  capabilities: RuntimeCapabilities | null | undefined
): Computer {
  if (!capabilities) return { graphicsBytes: null };
  const processorThreads = capabilities.processor_threads ?? undefined;
  const memoryBytes = capabilities.memory_bytes ?? null;
  const [card] = (capabilities.gpu?.devices ?? [])
    .filter((device) => !device.integrated)
    .sort((a, b) => (b.vram_mb ?? 0) - (a.vram_mb ?? 0));
  if (!card) return { graphicsBytes: 0, processorThreads, memoryBytes };
  return {
    graphicsName: card.name,
    graphicsBytes: card.vram_mb ? card.vram_mb * 1024 ** 2 : null,
    processorThreads,
    memoryBytes
  };
}
