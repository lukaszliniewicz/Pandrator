import { apiTimestamp } from './run-metrics';
import { apiJson } from './api';

/** How one program is told about Pandrator: a line to run, or an entry for its file. */
type AssistantProgram = {
  id: string;
  name: string;
  kind: 'command' | 'file';
  text: string;
  file: string | null;
  after: string | null;
};

export type AssistantConnection = {
  /** This browser runs on the computer of the installation. */
  here: boolean;
  ready: boolean;
  reason: string | null;
  programs: AssistantProgram[];
  remote: { origin: string; steps: string[] } | null;
  calls: { name: string; version: string | null; at: string }[];
  /** This person may choose the folders that an assistant can read. */
  folders: boolean;
};

export const assistantsApi = {
  connection: () =>
    apiJson<AssistantConnection>('/api/v1/automation/assistants')
};

const LATELY = 14 * 24 * 3_600_000;

export const calledLately = (
  calls: AssistantConnection['calls'],
  now = Date.now()
) => calls.some((call) => now - apiTimestamp(call.at) < LATELY);

const NAMES: Record<string, string> = {
  'claude-code': 'Claude Code',
  'claude-ai': 'Claude Desktop',
  'codex-mcp-client': 'Codex',
  opencode: 'OpenCode',
  'cursor-vscode': 'Cursor',
  'visual studio code': 'VS Code'
};

/** Programs announce themselves with technical names; an unknown one stays as it is. */
export function assistantName(name: string) {
  const known = name.trim().toLowerCase();
  return Object.hasOwn(NAMES, known) ? NAMES[known] : name;
}
