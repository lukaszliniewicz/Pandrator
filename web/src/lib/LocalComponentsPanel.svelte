<script lang="ts" module>
  import { onBrowserIdentityReset } from './browser-identity';
  import {
    MANAGER_TERMINAL_STATES,
    type ManagerOperation
  } from './manager-operation-store.svelte';

  /** A choice, and what was saved when it was made: a newer saved one counts. */
  type Choice = { value: string; saved: string };
  /**
   * What the person changed and has not applied yet; it outlives the page. Only
   * the change is kept: models are added elsewhere too, on the Manager's page or
   * by an assistant.
   */
  const choices = $state({
    compute: {} as Record<string, Choice>,
    options: {} as Record<string, Record<string, Choice>>,
    models: {} as Record<string, { added: string[]; removed: string[] }>
  });
  const chosen = (choice: Choice | undefined, saved: string) =>
    choice?.saved === saved ? choice.value : saved;
  /** The operation that applies the choices for these engines. */
  let applying: { operationId: string; componentIds: string[] } | null = null;

  // Nobody else signs in to them.
  onBrowserIdentityReset(() => {
    choices.compute = {};
    choices.options = {};
    choices.models = {};
    applying = null;
  });

  function forgetAppliedChoices(operation: ManagerOperation | null) {
    if (!applying || applying.operationId !== operation?.id) return;
    if (!MANAGER_TERMINAL_STATES.has(operation.state)) return;
    if (operation.state === 'succeeded')
      for (const componentId of applying.componentIds) {
        delete choices.compute[componentId];
        delete choices.options[componentId];
        delete choices.models[componentId];
      }
    applying = null;
  }
</script>

<script lang="ts">
  import { errorMessage } from './errors';
  import {
    CheckCircle2,
    ChevronDown,
    CircleAlert,
    Download,
    LoaderCircle,
    Play,
    RefreshCw,
    RotateCcw,
    Square,
    Trash2
  } from '@lucide/svelte';
  import { onMount, tick } from 'svelte';
  import { managerApi } from './admin-api';
  import { appState } from './app-state.svelte';
  import ManagerPlanDialog, {
    type ManagerPlan
  } from './ManagerPlanDialog.svelte';
  import type { AudioCppModelInfo } from './audio-cpp-catalogue';
  import ModelChooser from './ModelChooser.svelte';
  import { computerFrom } from './this-computer';
  import {
    managerOperationStore,
    operationNote,
    whenVisible
  } from './manager-operation-store.svelte';

  type ComputeVariant =
    'auto' | 'cpu' | 'cuda' | 'vulkan' | 'metal' | 'rocm' | 'wgpu';
  type InstallOptionChoice = {
    value: string;
    label: string;
    description?: string;
    requires?: Record<string, string[]>;
  };
  type InstallOption = {
    key: string;
    label: string;
    description?: string;
    state_field: 'options' | 'quantization';
    default: string;
    choices: InstallOptionChoice[];
  };
  type Definition = {
    id: string;
    label: string;
    description: string;
    guidance?: string;
    service_key?: string | null;
    compute_variants: ComputeVariant[];
    install_options?: InstallOption[];
    models?: Array<{
      id: string;
      label: string;
      description?: string;
      usage_note?: string;
      estimated_download_bytes?: number | null;
      model_info?: AudioCppModelInfo;
    }>;
    supported_actions: string[];
    catalogue_role?: 'primary' | 'compatibility';
    replacement_component_id?: string | null;
    default_port?: number | null;
  };
  type Inspection = {
    state: 'absent' | 'present' | 'degraded' | 'unknown' | 'unsupported';
    installed_version?: string | null;
    installed_revision?: string | null;
    installed_model_ids?: string[] | null;
    resolved?: {
      compute?: string;
      quantization?: string | null;
      platform?: string;
      options?: Record<string, unknown>;
    } | null;
    problems: string[];
  };
  type Component = {
    definition: Definition;
    desired?: {
      present: boolean;
      compute: ComputeVariant;
      quantization?: string | null;
      options?: Record<string, unknown>;
    } | null;
    inspection: Inspection;
    compute_choices?: Array<{ value: string; resolved?: string | null }>;
  };
  type Service = {
    id: string;
    component_id: string;
    desired_running: boolean;
    endpoint?: string | null;
    process?: { pid: number } | null;
    health?: {
      state: string;
      message?: string;
      details?: { since?: string };
    } | null;
    last_unrequested_restart?: { at: string; reason: string } | null;
  };
  type DoctorCheck = {
    id: string;
    category: string;
    status: 'pass' | 'warning' | 'error';
    message: string;
    repairable: boolean;
    repair_target?: string | null;
    details: Record<string, unknown>;
  };
  type DoctorReport = {
    healthy: boolean;
    summary: { pass: number; warning: number; error: number };
    checks: DoctorCheck[];
  };
  type ReleaseInventory = {
    current: Record<
      string,
      {
        version: string;
        channel: string;
        sequence: number;
      }
    >;
    items: Array<Record<string, unknown>>;
  };
  type LegacyReport = {
    source_digest: string;
    valid: boolean;
    already_imported: boolean;
    positively_identified: string[];
    unknown_paths: string[];
    warnings: string[];
    legacy_data?: {
      size_bytes?: number;
      file_count?: number;
      error?: string;
    };
  };
  type LegacyInventory = {
    available: boolean;
    report?: LegacyReport | null;
  };

  const status = $derived(managerOperationStore.status);
  let components = $state<Component[]>([]);
  let services = $state<Service[]>([]);
  let compatibilityOpen = $state(false);
  const computer = $derived(computerFrom(appState.capabilities));
  let pendingPlan = $state<ManagerPlan | null>(null);
  let planAction = $state('');
  /** An update of several engines leaves what was ticked, and not applied, alone. */
  let planTakesChoices = true;
  const operation = $derived(managerOperationStore.operation);
  let error = $state('');
  let notice = $state('');
  let loading = $state(true);
  let planning = $state('');
  let runtimeBusy = $state('');
  let doctor = $state<DoctorReport | null>(null);
  let doctorBusy = $state(false);
  let releases = $state<ReleaseInventory>({ current: {}, items: [] });
  let newerVersions = $state<Record<string, { newer: boolean | null }> | null>(
    null
  );
  let releaseManifest = $state<File | null>(null);
  let releaseOffline = $state(false);
  let releaseKeepStopped = $state(false);
  let releaseBusy = $state(false);
  let legacy = $state<LegacyInventory | null>(null);
  let legacyBusy = $state(false);
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let pollStopped = false;
  const componentGroups = $derived([
    {
      label: 'Installed',
      collapsed: false,
      muted: false,
      items: components.filter((component) =>
        ['present', 'degraded'].includes(component.inspection.state)
      )
    },
    {
      label: 'Not installed',
      collapsed: false,
      muted: false,
      items: components.filter(
        (component) =>
          !['present', 'degraded'].includes(component.inspection.state) &&
          !(component.definition.catalogue_role === 'compatibility')
      )
    },
    {
      label: 'Older engines',
      collapsed: true,
      muted: true,
      items: components.filter(
        (component) =>
          !['present', 'degraded'].includes(component.inspection.state) &&
          component.definition.catalogue_role === 'compatibility'
      )
    }
  ]);
  // An older Manager does not say what is newer; then every installed one
  // counts. Null is an engine taken from the newest state of its project.
  const updateCandidates = $derived(
    components.filter(
      (component) =>
        component.inspection.state === 'present' &&
        component.definition.supported_actions.includes('update') &&
        (!newerVersions ||
          (component.definition.id in newerVersions &&
            newerVersions[component.definition.id].newer !== false))
    )
  );
  const updateKnown = $derived(
    !newerVersions ||
      updateCandidates.some(
        (component) => newerVersions?.[component.definition.id]?.newer
      )
  );
  const operationBusy = $derived(
    Boolean(operation && !MANAGER_TERMINAL_STATES.has(operation.state))
  );

  const formatBytes = (value: number) => {
    if (!value) return 'No estimate';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let amount = value;
    let unit = 0;
    while (amount >= 1024 && unit < units.length - 1) {
      amount /= 1024;
      unit += 1;
    }
    return `${amount >= 10 || unit === 0 ? amount.toFixed(0) : amount.toFixed(1)} ${units[unit]}`;
  };

  const computeName = (variant: ComputeVariant) =>
    ({
      cpu: 'processor',
      cuda: 'NVIDIA graphics card (CUDA)',
      vulkan: 'graphics card (Vulkan)'
    })[variant as string] ?? variant.toUpperCase();

  const configuredCompute = (component: Component) =>
    component.desired?.compute ??
    (component.inspection.resolved?.compute as ComputeVariant | undefined) ??
    'auto';

  const selectedCompute = (component: Component) =>
    chosen(
      choices.compute[component.definition.id],
      configuredCompute(component)
    ) as ComputeVariant;

  const worksOnProcessor = (component: Component) => {
    const selected = selectedCompute(component);
    if (selected !== 'auto') return selected === 'cpu';
    // What it would choose now; the installation may be set to something else.
    const automatic = component.compute_choices?.find(
      (choice) => choice.value === 'auto'
    );
    return (
      (automatic?.resolved ?? component.inspection.resolved?.compute) === 'cpu'
    );
  };

  const normalizeInstallOptionValue = (
    component: Component,
    option: InstallOption,
    rawValue: unknown
  ) => {
    let value = String(rawValue ?? option.default).trim();
    if (
      component.definition.id === 'qwen_tts' &&
      option.key === 'initial_model'
    ) {
      const legacyAliases: Record<string, string> = {
        custom_voice: 'customvoice',
        both: 'base'
      };
      value = legacyAliases[value.toLowerCase()] ?? value.toLowerCase();
    }
    return option.choices.some((choice) => choice.value === value)
      ? value
      : option.default;
  };

  const configuredInstallOption = (
    component: Component,
    option: InstallOption
  ) => {
    const rawValue =
      option.state_field === 'quantization'
        ? (component.desired?.quantization ??
          component.inspection.resolved?.quantization)
        : (component.desired?.options?.[option.key] ??
          component.inspection.resolved?.options?.[option.key]);
    return normalizeInstallOptionValue(component, option, rawValue);
  };

  const selectedInstallOption = (component: Component, option: InstallOption) =>
    chosen(
      choices.options[component.definition.id]?.[option.key],
      configuredInstallOption(component, option)
    );

  const configuredModelIds = (component: Component) => {
    if (component.definition.id !== 'audio_cpp') return [];
    const supported = new Set(
      (component.definition.models ?? []).map((model) => model.id)
    );
    const inspected = component.inspection.installed_model_ids;
    // A damaged installation may have lost some: a repair brings them back.
    const raw =
      component.inspection.state === 'present' && inspected?.length
        ? inspected
        : (component.desired?.options?.models ??
          component.inspection.resolved?.options?.models ??
          inspected);
    return Array.isArray(raw)
      ? raw.map(String).filter((modelId) => supported.has(modelId))
      : [];
  };

  const selectedModels = (component: Component) => {
    const saved = configuredModelIds(component);
    const { added, removed } = choices.models[component.definition.id] ?? {
      added: [],
      removed: []
    };
    return [
      ...saved.filter((id) => !removed.includes(id)),
      ...added.filter((id) => !saved.includes(id))
    ];
  };

  function selectModels(component: Component, ids: string[]) {
    const saved = configuredModelIds(component);
    choices.models[component.definition.id] = {
      added: ids.filter((id) => !saved.includes(id)),
      removed: saved.filter((id) => !ids.includes(id))
    };
  }

  const modelChanges = (component: Component) => {
    const installed = new Set(configuredModelIds(component));
    const selected = new Set(selectedModels(component));
    const models = component.definition.models ?? [];
    const added = models.filter(
      (model) => selected.has(model.id) && !installed.has(model.id)
    );
    const removed = models.filter(
      (model) => installed.has(model.id) && !selected.has(model.id)
    );
    return {
      added,
      removed,
      addedBytes: added.reduce(
        (total, model) => total + Number(model.estimated_download_bytes || 0),
        0
      ),
      removedBytes: removed.reduce(
        (total, model) => total + Number(model.estimated_download_bytes || 0),
        0
      )
    };
  };

  const modelSelectionValid = (component: Component) =>
    component.definition.id !== 'audio_cpp' ||
    selectedModels(component).length > 0;

  const installChoiceAllowed = (
    component: Component,
    choice: InstallOptionChoice,
    values: Record<string, string> = {}
  ) =>
    Object.entries(choice.requires ?? {}).every(([dependency, allowed]) => {
      const dependencyOption = component.definition.install_options?.find(
        (option) => option.key === dependency
      );
      const selected =
        values[dependency] ??
        (dependencyOption
          ? selectedInstallOption(component, dependencyOption)
          : '');
      return allowed.includes(selected);
    });

  function selectInstallOption(
    component: Component,
    option: InstallOption,
    value: string
  ) {
    const options = component.definition.install_options ?? [];
    const values: Record<string, string> = Object.fromEntries(
      options.map((item) => [item.key, selectedInstallOption(component, item)])
    );
    values[option.key] = value;
    for (let pass = 0; pass < options.length; pass += 1) {
      let changed = false;
      for (const candidateOption of options) {
        const selected = values[candidateOption.key];
        const selectedChoice = candidateOption.choices.find(
          (choice) => choice.value === selected
        );
        if (
          selectedChoice &&
          installChoiceAllowed(component, selectedChoice, values)
        )
          continue;
        const replacement =
          candidateOption.choices.find(
            (choice) =>
              choice.value === candidateOption.default &&
              installChoiceAllowed(component, choice, values)
          ) ??
          candidateOption.choices.find((choice) =>
            installChoiceAllowed(component, choice, values)
          );
        if (replacement && replacement.value !== selected) {
          values[candidateOption.key] = replacement.value;
          changed = true;
        }
      }
      if (!changed) break;
    }
    choices.options[component.definition.id] = Object.fromEntries(
      options.map((item) => [
        item.key,
        {
          value: values[item.key],
          saved: configuredInstallOption(component, item)
        }
      ])
    );
  }

  const configurationChanged = (component: Component) =>
    selectedCompute(component) !== configuredCompute(component) ||
    (component.definition.id === 'audio_cpp' &&
      [...selectedModels(component)].sort().join('\n') !==
        [...configuredModelIds(component)].sort().join('\n')) ||
    (component.definition.install_options ?? []).some(
      (option) =>
        selectedInstallOption(component, option) !==
        configuredInstallOption(component, option)
    );

  const serviceFor = (component: Component) =>
    services.find(
      (service) =>
        service.id === component.definition.service_key ||
        service.component_id === component.definition.id
    );

  const slowLabel = (service: Service) => {
    const since = service.health?.details?.since;
    return since
      ? `Slow to answer since ${new Date(since).toLocaleTimeString([], { timeStyle: 'short' })}`
      : 'Slow to answer';
  };

  const runtimeStateFor = (component: Component, service?: Service) => {
    const health = service?.health?.state ?? 'unknown';
    let state: string = component.inspection.state;
    let label: string = component.inspection.state.replaceAll('_', ' ');
    if (service?.process) {
      const runningStates: Record<string, { state: string; label: string }> = {
        healthy: { state: 'running', label: 'Running' },
        starting: { state: 'starting', label: 'Starting' },
        degraded: { state: 'degraded', label: slowLabel(service) },
        unhealthy: { state: 'unhealthy', label: 'Not responding' },
        failed: { state: 'failed', label: 'Failed' }
      };
      ({ state, label } = runningStates[health] ?? {
        state: 'starting',
        label: 'Starting'
      });
    } else if (service?.desired_running) {
      ({ state, label } =
        health === 'failed'
          ? { state: 'failed', label: 'Failed' }
          : { state: 'restarting', label: 'Restarting' });
    } else if (component.inspection.state === 'degraded') {
      ({ state, label } = { state: 'degraded', label: 'Needs repair' });
    } else if (component.inspection.state === 'present' && service) {
      ({ state, label } =
        health === 'failed'
          ? { state: 'failed', label: 'Failed' }
          : { state: 'stopped', label: 'Stopped' });
    } else if (component.inspection.state === 'present') {
      ({ state, label } = {
        state: 'unavailable',
        label: 'Status unavailable'
      });
    } else if (component.inspection.state === 'absent') {
      label = 'Not installed';
    }

    const wantsToRun = Boolean(service?.process || service?.desired_running);
    const action =
      wantsToRun && component.definition.supported_actions.includes('stop')
        ? 'stop'
        : service &&
            component.inspection.state === 'present' &&
            component.definition.supported_actions.includes('start')
          ? 'start'
          : null;
    return { state, label, action };
  };

  function report(caught: unknown) {
    error = errorMessage(caught);
    notice = '';
  }

  async function loadNewerVersions() {
    try {
      newerVersions =
        (await managerApi.updates<{ components?: typeof newerVersions }>())
          .components ?? null;
    } catch {
      newerVersions = null;
    }
  }

  async function load() {
    try {
      await managerOperationStore.refresh();
      const currentStatus = managerOperationStore.status;
      if (!currentStatus?.available) {
        components = [];
        services = [];
        return;
      }
      const [componentPayload, servicePayload, releasePayload] =
        await Promise.all([
          managerApi.components<{ items: Component[] }>(),
          managerApi.services<{ items: Service[] }>(),
          managerApi.releases<ReleaseInventory>()
        ]);
      components = componentPayload.items.filter(
        (component) =>
          component.definition.id !== 'pandrator' &&
          Boolean(component.definition.service_key)
      );
      services = servicePayload.items;
      releases = releasePayload;
      forgetAppliedChoices(managerOperationStore.operation);
      void loadNewerVersions();
      error = '';
    } catch (caught) {
      report(caught);
    } finally {
      loading = false;
      scheduleServices();
    }
  }

  /** The browser looked for the linked component before the list was there. */
  async function showLinkedComponent() {
    const id = location.hash.slice(1);
    if (!id.startsWith('component-')) return;
    compatibilityOpen ||= componentGroups.some(
      (group) =>
        group.collapsed &&
        group.items.some((item) => `component-${item.definition.id}` === id)
    );
    await tick();
    document.getElementById(id)?.scrollIntoView({ block: 'start' });
  }

  async function refreshManagerState() {
    if (!status?.available) return;
    try {
      const servicePayload = await managerApi.services<{ items: Service[] }>();
      services = servicePayload.items;
    } catch (caught) {
      report(caught);
    }
  }

  async function pollServices() {
    await whenVisible();
    if (pollStopped) return;
    await refreshManagerState();
    scheduleServices();
  }

  /** Often while something changes, seldom otherwise, not at all unseen. */
  function scheduleServices() {
    if (pollTimer) clearTimeout(pollTimer);
    if (pollStopped) return;
    const settling =
      operationBusy ||
      services.some((service) =>
        service.process
          ? ['starting', 'unknown'].includes(service.health?.state ?? 'unknown')
          : service.desired_running
      );
    pollTimer = setTimeout(() => void pollServices(), settling ? 2500 : 10_000);
  }

  async function createPlan(
    component: Component,
    kind: 'install' | 'update' | 'repair' | 'remove'
  ) {
    if (!appState.isAdministrator) return;
    planning = component.definition.id;
    error = '';
    notice = '';
    const removing = kind === 'remove';
    try {
      const requestedOptions = {
        ...(component.inspection.resolved?.options ?? {}),
        ...(component.desired?.options ?? {})
      };
      let requestedQuantization =
        component.desired?.quantization ??
        component.inspection.resolved?.quantization ??
        null;
      for (const option of component.definition.install_options ?? []) {
        const value = removing
          ? configuredInstallOption(component, option)
          : selectedInstallOption(component, option);
        if (option.state_field === 'quantization')
          requestedQuantization = value;
        else requestedOptions[option.key] = value;
      }
      if (component.definition.id === 'audio_cpp' && !removing) {
        const models = selectedModels(component);
        if (!models.length)
          throw new Error('Select at least one audio.cpp model package.');
        requestedOptions.models = models;
      }
      pendingPlan = await managerApi.plan<ManagerPlan>({
        kind,
        desired: {
          [component.definition.id]: {
            present: !removing,
            compute: removing
              ? configuredCompute(component)
              : selectedCompute(component),
            quantization: requestedQuantization,
            options: {
              ...requestedOptions,
              start_after_install: !removing
            }
          }
        },
        expected_revision: status?.status?.configuration_revision
      });
      planTakesChoices = true;
      planAction = `${
        {
          install: 'Install',
          update: 'Update',
          repair: 'Repair',
          remove: 'Uninstall'
        }[kind]
      } ${component.definition.label}`;
    } catch (caught) {
      report(caught);
    } finally {
      planning = '';
    }
  }

  async function createBatchPlan() {
    if (!appState.isAdministrator) return;
    if (!updateCandidates.length || operationBusy || planning) return;
    planning = 'batch';
    const candidates = [...updateCandidates];
    error = '';
    notice = '';
    try {
      const desired = Object.fromEntries(
        candidates.map((component) => [
          component.definition.id,
          {
            present: true,
            compute: configuredCompute(component),
            quantization:
              component.desired?.quantization ??
              component.inspection.resolved?.quantization ??
              null,
            options: {
              ...(component.inspection.resolved?.options ?? {}),
              ...(component.desired?.options ?? {}),
              start_after_install: false
            }
          }
        ])
      );
      pendingPlan = await managerApi.plan<ManagerPlan>({
        kind: 'update',
        desired,
        expected_revision: status?.status?.configuration_revision
      });
      planTakesChoices = false;
      planAction =
        candidates.length === 1
          ? `Update ${candidates[0].definition.label}`
          : `Update ${candidates.length} engines`;
    } catch (caught) {
      report(caught);
    } finally {
      planning = '';
    }
  }

  async function executePlan() {
    if (!appState.isAdministrator) return;
    if (!pendingPlan) return;
    const plan = pendingPlan;
    const takesChoices = planTakesChoices;
    pendingPlan = null;
    try {
      const submitted = await managerApi.submit<ManagerOperation>({
        plan_id: plan.id,
        plan_digest: plan.digest,
        accepted_confirmations: plan.confirmations.map(
          (confirmation) => confirmation.key
        )
      });
      applying = {
        operationId: submitted.id,
        componentIds: takesChoices ? Object.keys(plan.desired ?? {}) : []
      };
      notice = 'The manager accepted the operation. You can leave this page.';
      managerOperationStore.setOperation(submitted);
      await managerOperationStore.refresh();
    } catch (caught) {
      report(caught);
    }
  }

  async function runtime(
    component: Component,
    action: 'start' | 'stop' | 'restart'
  ) {
    if (!appState.isAdministrator) return;
    const serviceId = component.definition.service_key;
    if (!serviceId) return;
    runtimeBusy = component.definition.id;
    try {
      await managerApi.runtime(action, [serviceId]);
      notice =
        action === 'stop'
          ? `${component.definition.label} stopped.`
          : `${component.definition.label} is starting.`;
      await load();
    } catch (caught) {
      report(caught);
    } finally {
      runtimeBusy = '';
    }
  }

  async function cancelOperation() {
    if (!appState.isAdministrator) return;
    if (!operation) return;
    try {
      notice =
        'Cancellation requested. The manager will stop at a safe boundary.';
      await managerOperationStore.cancel();
    } catch (caught) {
      report(caught);
    }
  }

  async function runDoctor() {
    doctorBusy = true;
    try {
      doctor = await managerApi.doctor<DoctorReport>();
      notice = doctor.healthy
        ? 'Diagnostics completed without errors.'
        : 'Diagnostics found errors. Review the repair targets below.';
      error = '';
    } catch (caught) {
      report(caught);
    } finally {
      doctorBusy = false;
    }
  }

  async function createReleasePlan() {
    if (!appState.isAdministrator) return;
    if (!releaseManifest) {
      error = 'Choose the release file first.';
      return;
    }
    if (releaseManifest.size > 1024 * 1024) {
      error = 'This is not a release file: it is larger than 1 MB.';
      return;
    }
    releaseBusy = true;
    error = '';
    try {
      const manifest: unknown = JSON.parse(await releaseManifest.text());
      if (
        !manifest ||
        Array.isArray(manifest) ||
        typeof manifest !== 'object'
      ) {
        throw new Error('This is not a release file.');
      }
      pendingPlan = await managerApi.releasePlan<ManagerPlan>({
        manifest: manifest as Record<string, unknown>,
        expected_revision: status?.status?.configuration_revision,
        offline: releaseOffline,
        start_after_activation: !releaseKeepStopped
      });
      planAction = 'Install this update';
    } catch (caught) {
      report(caught);
    } finally {
      releaseBusy = false;
    }
  }

  async function inspectLegacy() {
    legacyBusy = true;
    error = '';
    try {
      legacy = await managerApi.legacy<LegacyInventory>();
      notice = legacy.available
        ? 'Legacy workspace inspection completed without changing the host.'
        : 'No legacy installer configuration was found.';
    } catch (caught) {
      report(caught);
    } finally {
      legacyBusy = false;
    }
  }

  async function importLegacy() {
    if (!appState.isAdministrator) return;
    const reviewed = legacy?.report;
    if (!reviewed) return;
    const action = reviewed.valid ? 'import' : 'quarantine';
    if (
      !window.confirm(
        `Confirm ${action} of the exact legacy configuration with digest ${reviewed.source_digest}?`
      )
    )
      return;
    legacyBusy = true;
    error = '';
    try {
      const result = await managerApi.importLegacy<{
        restart_manager_required: boolean;
        report: LegacyReport;
      }>({
        source_digest: reviewed.source_digest,
        confirmed: true
      });
      legacy = {
        available: true,
        report: { ...result.report, already_imported: true }
      };
      notice = result.restart_manager_required
        ? 'Legacy state imported. Restart the manager before starting imported services.'
        : 'Legacy configuration import completed.';
      await load();
    } catch (caught) {
      report(caught);
    } finally {
      legacyBusy = false;
    }
  }

  function repairDiagnostic(check: DoctorCheck) {
    if (!appState.isAdministrator) return;
    const target = String(check.repair_target ?? '');
    if (!target.startsWith('component:')) return;
    const componentId = target.slice('component:'.length);
    const component = components.find(
      (candidate) => candidate.definition.id === componentId
    );
    if (component) void createPlan(component, 'repair');
  }

  onMount(() => {
    let lastTerminal =
      operation && MANAGER_TERMINAL_STATES.has(operation.state)
        ? `${operation.id}:${operation.state}`
        : '';
    const disconnectOperation = managerOperationStore.connect((current) => {
      if (!current || !MANAGER_TERMINAL_STATES.has(current.state)) return;
      const terminal = `${current.id}:${current.state}`;
      if (terminal === lastTerminal) return;
      lastTerminal = terminal;
      if (current.state === 'succeeded')
        notice = 'Local component changes completed.';
      else error = operationNote(current) || 'The changes were not completed.';
      void load();
    });
    void load().then(showLinkedComponent);
    return () => {
      disconnectOperation();
      pollStopped = true;
      if (pollTimer) clearTimeout(pollTimer);
    };
  });
</script>

<section>
  <div class="flex flex-wrap items-end gap-4">
    <div>
      <h2 class="mt-1 text-2xl font-semibold">
        Install and run speech providers
      </h2>
      <p class="muted mt-2 max-w-3xl text-sm">
        Install models and start or stop local speech providers.
      </p>
    </div>
    <div class="flex flex-wrap items-center gap-2">
      <button class="btn btn-secondary" onclick={load} disabled={loading}>
        <RefreshCw size={16} class={loading ? 'animate-spin' : ''} /> Refresh
      </button>
      <button
        class="btn btn-secondary"
        disabled={!appState.isAdministrator ||
          loading ||
          Boolean(planning) ||
          Boolean(runtimeBusy) ||
          operationBusy ||
          !updateCandidates.length}
        onclick={createBatchPlan}
      >
        {#if planning === 'batch'}<LoaderCircle
            class="animate-spin"
            size={15}
          />{:else}<RefreshCw size={15} />{/if}
        {updateCandidates.length
          ? `${updateKnown ? 'Review' : 'Look for'} updates (${updateCandidates.length})`
          : 'Nothing to update'}
      </button>
    </div>
  </div>

  {#if !appState.isAdministrator}
    <p
      class="muted mt-4 rounded-xl border border-[var(--line)] p-3 text-sm"
      role="status"
    >
      An Administrator manages local services and installs or downloads models.
      You can view the installed components here.
    </p>
  {/if}

  {#if error}
    <div
      role="alert"
      class="mt-4 flex items-start gap-2 rounded-xl border border-red-400/40 bg-red-500/10 px-4 py-3 text-sm"
    >
      <CircleAlert class="mt-0.5 shrink-0" size={16} /><span>{error}</span>
    </div>
  {/if}
  {#if notice}
    <div
      role="status"
      class="mt-4 flex items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--accent-soft)] px-4 py-3 text-sm"
    >
      <CheckCircle2 size={16} />{notice}
    </div>
  {/if}

  {#if loading}
    <div class="muted mt-6 flex items-center gap-2 text-sm">
      <LoaderCircle class="animate-spin" size={16} /> Contacting the local manager…
    </div>
  {:else if !status?.available}
    <div class="mt-5 rounded-2xl border border-[var(--line)] p-5">
      <div class="flex items-start gap-3">
        <CircleAlert class="mt-0.5 shrink-0 text-amber-500" size={19} />
        <div>
          <h3 class="font-semibold">Local manager unavailable</h3>
          <p class="muted mt-1 text-sm">
            {status?.error?.message ??
              'Start Pandrator Manager to install or supervise local services.'}
          </p>
          <p class="muted mt-2 text-xs">
            Existing external providers and normal Pandrator workflows are not
            affected. Run <code>pandrator-manager open --recovery</code> on this computer
            for recovery.
          </p>
        </div>
      </div>
    </div>
  {:else}
    {#if operation && !MANAGER_TERMINAL_STATES.has(operation.state)}
      <div
        class="mt-5 rounded-2xl border border-[var(--accent)] bg-[var(--accent-soft)] p-4"
      >
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div class="text-sm font-semibold">
              Changing your local models and services
            </div>
            <div class="muted mt-1 text-xs">{operationNote(operation)}</div>
          </div>
          <button
            class="btn btn-sm btn-secondary"
            disabled={!appState.isAdministrator}
            onclick={cancelOperation}>Cancel safely</button
          >
        </div>
        <div class="mt-3 h-2 overflow-hidden rounded-full bg-black/10">
          <div
            class="h-full rounded-full bg-[var(--accent)] transition-[width]"
            style={`width:${Math.round(operation.progress * 100)}%`}
          ></div>
        </div>
      </div>
    {/if}

    <div class="mt-6 space-y-7">
      {#each componentGroups as group (group.label)}
        {#if group.items.length}<section>
            <div class="mb-3 flex items-center gap-2">
              {#if group.collapsed}
                <button
                  type="button"
                  class="muted flex items-center gap-2 text-sm font-semibold"
                  aria-expanded={compatibilityOpen}
                  onclick={() => (compatibilityOpen = !compatibilityOpen)}
                >
                  <ChevronDown
                    size={16}
                    class={`transition-transform ${compatibilityOpen ? 'rotate-180' : ''}`}
                  />
                  <span>{group.label}</span>
                </button>
              {:else}
                <h3 class="text-sm font-semibold">{group.label}</h3>
              {/if}
              <span
                class="muted rounded-full border border-[var(--line)] px-2 py-0.5 text-[.65rem] font-bold"
                >{group.items.length}</span
              >
            </div>
            {#if !group.collapsed || compatibilityOpen}
              <div class="grid gap-3">
                {#each group.items as component (component.definition.id)}
                  {@const service = serviceFor(component)}
                  {@const runtimeState = runtimeStateFor(component, service)}
                  {@const installed = component.inspection.state === 'present'}
                  {@const degraded = component.inspection.state === 'degraded'}
                  {@const installedVersion =
                    component.inspection.installed_version?.trim() ?? ''}
                  {@const installedRevision =
                    component.inspection.installed_revision?.trim() ?? ''}
                  {@const busy =
                    !appState.isAdministrator ||
                    planning === component.definition.id ||
                    runtimeBusy === component.definition.id ||
                    Boolean(
                      operation && !MANAGER_TERMINAL_STATES.has(operation.state)
                    )}
                  <article
                    id={`component-${component.definition.id}`}
                    class="scroll-mt-24 rounded-2xl border border-[var(--line)] p-4"
                    class:opacity-75={group.muted}
                  >
                    <div class="flex items-start justify-between gap-3">
                      <div>
                        <div class="font-semibold">
                          {component.definition.label}
                          {#if component.definition.catalogue_role === 'compatibility'}<span
                              class="muted ml-2 text-xs font-normal"
                              >Older engine</span
                            >{/if}
                        </div>
                        <div class="muted mt-1 text-xs">
                          {runtimeState.label}
                          {component.definition.default_port
                            ? ` · port ${component.definition.default_port}`
                            : ''}
                        </div>
                        {#if service?.last_unrequested_restart}
                          <div class="muted mt-1 text-xs">
                            Restarted automatically on {new Date(
                              service.last_unrequested_restart.at
                            ).toLocaleString([], {
                              dateStyle: 'medium',
                              timeStyle: 'short'
                            })}{service.last_unrequested_restart.reason
                              ? `: ${service.last_unrequested_restart.reason}`
                              : ''}
                          </div>
                        {/if}
                        {#if installedVersion || installedRevision}
                          <div class="muted mt-1 text-xs">
                            {#if installedVersion}<span
                                title={'Installed version ' + installedVersion}
                                >v{installedVersion}</span
                              >{/if}
                            {#if installedVersion && installedRevision}
                              <span class="mx-1">·</span>
                            {/if}
                            {#if installedRevision}<span
                                title={'Installed revision ' +
                                  installedRevision}
                                >rev {installedRevision.slice(0, 8)}</span
                              >{/if}
                          </div>
                        {/if}
                      </div>
                      <span
                        class={`status-dot ${runtimeState.state}`}
                        title={runtimeState.label}
                      ></span>
                    </div>

                    {#if component.inspection.problems?.length}
                      <p class="mt-3 text-xs text-amber-600">
                        {component.inspection.problems.join(' ')}
                      </p>
                    {/if}

                    {#if component.definition.description}
                      <p class="muted mt-3 text-xs leading-relaxed">
                        {component.definition.description}
                      </p>
                    {/if}

                    {#if component.definition.compute_variants.length > 1}
                      <label class="mt-4 block text-xs font-semibold">
                        Use this computer's
                        <select
                          class="field"
                          value={selectedCompute(component)}
                          disabled={busy}
                          onchange={(event) =>
                            (choices.compute[component.definition.id] = {
                              value: event.currentTarget.value,
                              saved: configuredCompute(component)
                            })}
                        >
                          <option value="auto">Automatic</option>
                          {#each component.definition.compute_variants as variant}
                            <option value={variant}
                              >{computeName(variant)}</option
                            >
                          {/each}
                        </select>
                      </label>
                    {/if}

                    {#if component.definition.install_options?.length}
                      <div class="mt-4 grid gap-3 sm:grid-cols-2">
                        {#each component.definition.install_options as option}
                          <label class="block text-xs font-semibold">
                            {option.label}
                            <select
                              class="field"
                              value={selectedInstallOption(component, option)}
                              disabled={busy}
                              onchange={(event) =>
                                selectInstallOption(
                                  component,
                                  option,
                                  event.currentTarget.value
                                )}
                            >
                              {#each option.choices as choice}
                                <option
                                  value={choice.value}
                                  disabled={!installChoiceAllowed(
                                    component,
                                    choice
                                  )}>{choice.label}</option
                                >
                              {/each}
                            </select>
                            {#if option.description}
                              <span
                                class="muted mt-1 block font-normal leading-relaxed"
                              >
                                {option.description}
                              </span>
                            {/if}
                          </label>
                        {/each}
                      </div>
                    {/if}

                    {#if component.definition.id === 'audio_cpp' && component.definition.models?.length}
                      <fieldset class="mt-4">
                        <legend class="text-xs font-semibold"> Models </legend>
                        <p class="muted mt-1 text-xs leading-relaxed">
                          Install only what you expect to use. You can add or
                          remove models later.
                          <a
                            href="/models"
                            target="_blank"
                            class="font-semibold text-[var(--accent)]"
                            >Compare models, languages and licences.</a
                          >
                        </p>
                        {#if modelChanges(component).added.length || modelChanges(component).removed.length}
                          <div
                            class="mt-3 rounded-xl border border-[var(--line)] bg-[var(--paper)] px-3 py-2 text-xs"
                          >
                            {#if modelChanges(component).added.length}
                              <div>
                                <strong>Add:</strong>
                                {modelChanges(component)
                                  .added.map((model) => model.label)
                                  .join(', ')}
                                {#if modelChanges(component).addedBytes}
                                  <span class="muted">
                                    · {formatBytes(
                                      modelChanges(component).addedBytes
                                    )}
                                    download
                                  </span>
                                {/if}
                              </div>
                            {/if}
                            {#if modelChanges(component).removed.length}
                              <div
                                class:mt-1={modelChanges(component).added
                                  .length}
                              >
                                <strong>Remove:</strong>
                                {modelChanges(component)
                                  .removed.map((model) => model.label)
                                  .join(', ')}
                                {#if modelChanges(component).removedBytes}
                                  <span class="muted">
                                    · {formatBytes(
                                      modelChanges(component).removedBytes
                                    )}
                                    from the active model set
                                  </span>
                                {/if}
                              </div>
                            {/if}
                          </div>
                        {/if}
                        <ModelChooser
                          packages={component.definition.models}
                          installed={component.inspection.installed_model_ids ??
                            []}
                          selected={selectedModels(component)}
                          detected={{
                            ...computer,
                            processorOnly: worksOnProcessor(component)
                          }}
                          disabled={busy}
                          onselect={(ids) => selectModels(component, ids)}
                        />
                        {#if !modelSelectionValid(component)}
                          <p class="mt-2 text-xs font-semibold text-amber-600">
                            Choose at least one model.
                          </p>
                        {/if}
                      </fieldset>
                    {/if}

                    <div class="mt-4 flex flex-wrap gap-2">
                      {#if !installed && !degraded && component.definition.supported_actions.includes('install')}
                        <button
                          class="btn btn-sm btn-primary"
                          disabled={busy || !modelSelectionValid(component)}
                          onclick={() => createPlan(component, 'install')}
                        >
                          <Download size={13} /> Install locally
                        </button>
                      {/if}
                      {#if degraded && component.definition.supported_actions.includes('repair')}
                        <button
                          class="btn btn-sm btn-primary"
                          disabled={busy || !modelSelectionValid(component)}
                          onclick={() => createPlan(component, 'repair')}
                        >
                          <RotateCcw size={13} /> Repair
                        </button>
                      {/if}
                      {#if installed && component.definition.supported_actions.includes('update')}
                        <button
                          class="btn btn-sm btn-secondary"
                          disabled={busy || !modelSelectionValid(component)}
                          onclick={() => createPlan(component, 'update')}
                        >
                          <RefreshCw size={13} />
                          {configurationChanged(component)
                            ? component.definition.id === 'audio_cpp' &&
                              (modelChanges(component).added.length ||
                                modelChanges(component).removed.length)
                              ? 'Apply model changes'
                              : 'Apply configuration'
                            : 'Check/update'}
                        </button>
                      {/if}
                      {#if runtimeState.action === 'start'}
                        <button
                          class="btn btn-sm btn-secondary"
                          disabled={busy}
                          onclick={() => runtime(component, 'start')}
                        >
                          <Play size={13} /> Start
                        </button>
                      {/if}
                      {#if runtimeState.action === 'stop'}
                        <button
                          class="btn btn-sm btn-secondary"
                          disabled={busy}
                          onclick={() => runtime(component, 'stop')}
                        >
                          <Square size={13} /> Stop
                        </button>
                      {/if}
                      {#if (installed || degraded) && component.definition.supported_actions.includes('remove')}
                        <button
                          class="btn btn-sm btn-secondary text-[var(--danger)]"
                          disabled={busy}
                          onclick={() => createPlan(component, 'remove')}
                        >
                          <Trash2 size={13} /> Uninstall
                        </button>
                      {/if}
                    </div>
                  </article>
                {/each}
              </div>
            {/if}
          </section>{/if}
      {/each}
    </div>

    <section class="mt-8 rounded-2xl border border-[var(--line)] p-5">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 class="mt-1 text-xl font-semibold">
            Checks, import and uninstall
          </h3>
          <p class="muted mt-2 max-w-3xl text-sm">
            Check the installation, bring over an older Pandrator folder, or
            remove Pandrator from this computer.
          </p>
        </div>
        <button
          class="btn btn-secondary"
          disabled={doctorBusy}
          onclick={runDoctor}
        >
          {#if doctorBusy}<LoaderCircle
              class="animate-spin"
              size={15}
            />{:else}<RotateCcw size={15} />{/if}
          Check the installation
        </button>
      </div>

      {#if doctor}
        <div class="mt-4 rounded-xl border border-[var(--line)] p-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <strong
              >{doctor.healthy
                ? 'Nothing is broken'
                : `${doctor.summary.error} ${doctor.summary.error === 1 ? 'problem' : 'problems'} to repair`}</strong
            >
            <span class="muted text-xs"
              >{doctor.summary.pass} checks passed</span
            >
          </div>
          <div class="mt-3 space-y-2">
            {#each doctor.checks.filter((check) => check.status !== 'pass') as check}
              <div class="rounded-xl border border-[var(--line)] p-3 text-sm">
                <div class="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <strong
                      class={check.status === 'error'
                        ? 'text-[var(--danger)]'
                        : 'text-amber-600'}
                      title={check.id}
                      >{check.status === 'error'
                        ? 'Problem'
                        : 'Worth knowing'}</strong
                    >
                    <p class="muted mt-1 text-xs">{check.message}</p>
                  </div>
                  {#if check.repairable && String(check.repair_target ?? '').startsWith('component:')}
                    <button
                      class="btn btn-sm btn-secondary"
                      disabled={!appState.isAdministrator}
                      onclick={() => repairDiagnostic(check)}
                      >Review repair</button
                    >
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        </div>
      {/if}

      <div class="mt-4 grid gap-4 lg:grid-cols-2">
        <div class="rounded-xl border border-[var(--line)] p-4">
          <h4 class="font-semibold">Import from the old desktop version</h4>
          <p class="muted mt-1 text-xs">
            Finds what an older Pandrator installed and takes it over. Your
            projects, voices and files stay where they are.
          </p>
          <button
            class="btn btn-secondary mt-4"
            disabled={legacyBusy}
            onclick={inspectLegacy}
          >
            {#if legacyBusy}<LoaderCircle
                class="animate-spin"
                size={15}
              />{:else}<RotateCcw size={15} />{/if}
            Look for an older installation
          </button>
          {#if legacy}
            <div
              class="mt-3 rounded-xl border border-[var(--line)] p-3 text-xs"
            >
              {#if !legacy.available || !legacy.report}
                <span class="muted">No older installation was found.</span>
              {:else}
                <strong>
                  {legacy.report.valid
                    ? `Recognised: ${legacy.report.positively_identified.length} ${legacy.report.positively_identified.length === 1 ? 'component' : 'components'}`
                    : 'Its settings file is damaged and can only be set aside'}
                </strong>
                {#if !legacy.report.legacy_data?.error}
                  <div class="muted mt-1">
                    Your files there: {legacy.report.legacy_data?.file_count ??
                      0},
                    {formatBytes(legacy.report.legacy_data?.size_bytes ?? 0)}
                  </div>
                {:else}
                  <div class="mt-1 text-amber-600">
                    {legacy.report.legacy_data.error}
                  </div>
                {/if}
                {#if legacy.report.unknown_paths.length}
                  <div class="mt-1 text-amber-600">
                    Not recognised, left as they are: {legacy.report.unknown_paths.join(
                      ', '
                    )}
                  </div>
                {/if}
                {#each legacy.report.warnings as warning}
                  <div class="mt-1 text-amber-600">{warning}</div>
                {/each}
                {#if legacy.report.already_imported}
                  <div class="muted mt-2">
                    This installation has already been imported.
                  </div>
                {:else}
                  <button
                    class="btn btn-sm btn-secondary mt-3"
                    disabled={!appState.isAdministrator || legacyBusy}
                    onclick={importLegacy}
                  >
                    {legacy.report.valid
                      ? 'Import it'
                      : 'Set the damaged file aside'}
                  </button>
                {/if}
              {/if}
            </div>
          {/if}
        </div>

        <div class="rounded-xl border border-[var(--line)] p-4">
          <h4 class="font-semibold">Update from a file</h4>
          <p class="muted mt-1 text-xs">
            For a computer without a connection. Installed now: Pandrator {releases
              .current.pandrator?.version ?? 'unknown'}, Manager {releases
              .current['pandrator-manager']?.version ?? 'unknown'}.
          </p>
          <label class="mt-4 block text-xs font-semibold">
            Release file (JSON, signed by the project)
            <input
              class="field"
              type="file"
              accept="application/json,.json"
              onchange={(event) =>
                (releaseManifest = event.currentTarget.files?.[0] ?? null)}
            />
          </label>
          <label class="mt-3 flex items-start gap-2 text-xs">
            <input
              type="checkbox"
              bind:checked={releaseOffline}
              class="mt-0.5"
            />
            Use only what has already been downloaded
          </label>
          <label class="mt-2 flex items-start gap-2 text-xs">
            <input
              type="checkbox"
              bind:checked={releaseKeepStopped}
              class="mt-0.5"
            />
            Leave Pandrator stopped afterwards
          </label>
          <button
            class="btn btn-primary mt-4"
            disabled={!appState.isAdministrator || releaseBusy}
            onclick={createReleasePlan}
          >
            {#if releaseBusy}<LoaderCircle
                class="animate-spin"
                size={15}
              />{:else}<Download size={15} />{/if}
            Review this update
          </button>
        </div>

        <div class="rounded-xl border border-[var(--line)] p-4">
          <h4 class="font-semibold">Uninstall Pandrator</h4>
          <p class="muted mt-1 text-xs">
            Removes the program and what the Manager installed. Your projects
            and recordings stay unless you choose otherwise there. If you
            installed the Manager with pipx, uv or pip, remove it there too.
          </p>
          <p class="mt-3 text-sm">
            This is done on the Manager's own page. Choose <strong
              >Open setup / recovery</strong
            >
            from the Pandrator icon near the clock, or run
            <code>pandrator-manager open --recovery</code>. Then choose
            <strong>Maintenance</strong> and
            <strong>Uninstall Pandrator</strong>.
          </p>
        </div>
      </div>
    </section>
  {/if}
</section>

{#if pendingPlan && appState.isAdministrator}
  <ManagerPlanDialog
    plan={pendingPlan}
    action={planAction}
    onclose={() => (pendingPlan = null)}
    onconfirm={executePlan}
  />
{/if}

<style>
  .field {
    margin-top: 0.4rem;
    width: 100%;
    border: 1px solid var(--line);
    border-radius: 0.72rem;
    background: var(--paper);
    padding: 0.55rem 0.65rem;
    color: var(--ink);
  }
  .status-dot {
    display: block;
    width: 0.65rem;
    height: 0.65rem;
    border-radius: 999px;
    background: var(--muted);
    opacity: 0.5;
  }
  .status-dot.running {
    background: var(--success);
    opacity: 1;
  }
  .status-dot.starting,
  .status-dot.restarting {
    background: var(--accent);
    opacity: 1;
    animation: pulse 1.4s ease-in-out infinite;
  }
  .status-dot.degraded {
    background: #d97706;
    opacity: 1;
  }
  .status-dot.unhealthy,
  .status-dot.failed {
    background: #dc2626;
    opacity: 1;
  }
  @keyframes pulse {
    50% {
      opacity: 0.45;
    }
  }
</style>
