<script lang="ts">
  import { projectLinkUrl } from './project-link-context';
  import { errorMessage } from './errors';
  import {
    Check,
    Crop,
    Eraser,
    Layers3,
    LoaderCircle,
    Redo2,
    Save,
    SplitSquareHorizontal,
    Trash2,
    Undo2
  } from '@lucide/svelte';
  import { pdfApi } from './admin-api';
  import { onMount, onDestroy, untrack } from 'svelte';
  import { version } from '$app/environment';
  import * as pdfjs from 'pdfjs-dist';
  import type { PDFDocumentProxy } from 'pdfjs-dist';
  import type { PageViewport } from 'pdfjs-dist/types/src/display/page_viewport';
  import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url';
  import pdfjsFiles from 'virtual:pdfjs-files';
  import GuidedTour from './GuidedTour.svelte';
  import PdfPageThumbnail from './PdfPageThumbnail.svelte';
  import ReviewWorkspace from './ReviewWorkspace.svelte';
  import UnsavedChangesDialog from './UnsavedChangesDialog.svelte';
  import { guardEditorNavigation } from './editor-navigation';

  // Refresh the response headers as well as the worker bytes after an update.
  pdfjs.GlobalWorkerOptions.workerSrc = `${workerUrl}?v=${encodeURIComponent(version)}`;

  const MAX_STACK_PREVIEW_PAGES = 24;

  type Rect = { x0: number; y0: number; x1: number; y1: number };
  type PageInfo = {
    original_page: number;
    page_number: number;
    side: 'left' | 'right';
    rotation: number;
    media_box: Rect;
    crop_box: Rect;
    width: number;
    height: number;
  };
  type Metadata = {
    page_count: number;
    first_page_side: 'left' | 'right';
    pages: PageInfo[];
  };
  type Plan = {
    first_page_side: 'left' | 'right';
    crops: { original_page: number; rect: Rect }[];
    whiteouts: { original_page: number; rect: Rect; color: number[] }[];
    deleted_pages: number[];
  };

  let {
    sessionId,
    source,
    onclose
  }: {
    sessionId: string;
    source: { id: string; filename: string };
    onclose: () => void;
  } = $props();
  let inspected = $state.raw<Metadata | null>(null);
  let document = $state<PDFDocumentProxy | null>(null);
  let canvas = $state<HTMLCanvasElement>();
  let tourOpen = $state(false);
  const tourSteps = [
    {
      section: 'PDF',
      title: 'Stacks expose shared margins',
      body: 'Compare translucent all-page, left-page, or right-page stacks. Membership always follows original page identity.'
    },
    {
      section: 'PDF',
      title: 'Geometry remains exact',
      body: 'Draw crops or whiteouts on a stack or single page. Coordinates are transformed back into original PDF space.'
    },
    {
      section: 'PDF',
      title: 'Edits are reversible',
      body: 'Undo, redo, mark deletions, and change first-page side. Applying edits always creates a derived PDF.'
    }
  ];
  let loading = $state(true);
  let active = true;
  let loadingTask: ReturnType<typeof pdfjs.getDocument> | undefined;
  onDestroy(() => {
    active = false;
    renderEpoch++;
    void loadingTask?.destroy().catch(() => undefined);
  });
  let applying = $state(false);
  let error = $state('');
  let mode = $state<'all' | 'left' | 'right' | 'single' | 'selection'>('all');
  let selectedPage = $state(0);
  let pageSelection = $state('1-2');
  let whiteoutColor = $state('#ffffff');
  let opacity = $state(0.18);
  let tool = $state<'crop' | 'whiteout'>('crop');
  let drawing = $state(false);
  let dragStart = $state<{ x: number; y: number } | null>(null);
  let dragCurrent = $state<{ x: number; y: number } | null>(null);
  let activeViewport = $state<PageViewport | null>(null);
  let activeOffset = $state({ x: 0, y: 0 });
  let activePageIndex = $state(0);
  let renderEpoch = 0;
  let renderedStackPages: HTMLCanvasElement[] = [];
  let renderProgress = $state('');
  let previewReady = $state(false);
  let rendering = $state(false);
  let plan = $state<Plan>({
    first_page_side: 'right',
    crops: [],
    whiteouts: [],
    deleted_pages: []
  });
  // The side of a page follows from the plan, so Undo turns the sets back too.
  const metadata = $derived.by<Metadata | null>(() => {
    if (!inspected) return null;
    const first = plan.first_page_side;
    const second = first === 'right' ? 'left' : 'right';
    return {
      ...inspected,
      first_page_side: first,
      pages: inspected.pages.map((page) => ({
        ...page,
        side: page.original_page % 2 ? second : first
      }))
    };
  });
  let undoStack = $state<Plan[]>([]);
  let redoStack = $state<Plan[]>([]);
  let resultMessage = $state('');
  let fullStackPreview = $state(false);
  let stackPreviewCounts = $state({ rendered: 0, targeted: 0 });

  let toolsOpen = $state(false);
  let baseline = $state(untrack(() => JSON.stringify(plan)));
  let pendingLeave = $state<(() => void) | null>(null);
  const dirty = $derived(JSON.stringify(plan) !== baseline);
  function requestLeave(action = onclose) {
    if (applying) return;
    if (dirty) pendingLeave = action;
    else action();
  }
  guardEditorNavigation({
    dirty: () => dirty,
    pending: () => applying,
    requestLeave
  });
  const clone = (value: Plan): Plan => JSON.parse(JSON.stringify(value));

  function pushUndo() {
    undoStack = [...undoStack, clone(plan)].slice(-30);
    redoStack = [];
  }

  function undo() {
    const previous = undoStack.at(-1);
    if (!previous) return;
    redoStack = [...redoStack, clone(plan)];
    plan = previous;
    undoStack = undoStack.slice(0, -1);
    render();
  }

  function redo() {
    const next = redoStack.at(-1);
    if (!next) return;
    undoStack = [...undoStack, clone(plan)];
    plan = next;
    redoStack = redoStack.slice(0, -1);
    render();
  }

  async function load() {
    loading = true;
    try {
      loadingTask = pdfjs.getDocument({
        url: projectLinkUrl(`/api/v1/artifacts/${source.id}/content`),
        withCredentials: true,
        wasmUrl: `${pdfjsFiles}wasm/`,
        cMapUrl: `${pdfjsFiles}cmaps/`,
        cMapPacked: true
      });
      const [nextMetadata, nextDocument] = await Promise.all([
        pdfApi.inspect<Metadata>(source.id, plan.first_page_side),
        loadingTask.promise
      ]);
      if (!active) return;
      inspected = nextMetadata;
      document = nextDocument;
    } catch (caught) {
      if (active) error = errorMessage(caught);
    } finally {
      if (active) loading = false;
    }
  }

  function visiblePages() {
    if (!metadata) return [];
    if (mode === 'single') return [selectedPage];
    if (mode === 'selection') {
      const pages = new Set<number>();
      for (const part of pageSelection.split(',')) {
        const [first, last] = part
          .trim()
          .split('-')
          .map((value) => Number(value));
        if (!Number.isFinite(first)) continue;
        for (
          let page = Math.max(1, first);
          page <=
          Math.min(metadata.page_count, Number.isFinite(last) ? last : first);
          page++
        )
          pages.add(page - 1);
      }
      return [...pages];
    }
    if (mode === 'left' || mode === 'right')
      return metadata.pages
        .filter((page) => page.side === mode)
        .map((page) => page.original_page);
    return metadata.pages.map((page) => page.original_page);
  }

  function previewPages(pages: number[]) {
    if (fullStackPreview || pages.length <= MAX_STACK_PREVIEW_PAGES)
      return pages;
    return Array.from(
      new Set(
        Array.from(
          { length: MAX_STACK_PREVIEW_PAGES },
          (_, index) =>
            pages[
              Math.round(
                (index * (pages.length - 1)) / (MAX_STACK_PREVIEW_PAGES - 1)
              )
            ]
        )
      )
    );
  }

  const targetPageCount = $derived(
    visiblePages().filter((page) => !plan.deleted_pages.includes(page)).length
  );

  function compositeRenderedPages() {
    if (!canvas || !renderedStackPages.length) return;
    const context = canvas.getContext('2d');
    if (!context) return;
    context.clearRect(0, 0, canvas.width, canvas.height);
    renderedStackPages.forEach((pageCanvas, index) => {
      context.globalAlpha = index === 0 ? 1 : opacity;
      context.drawImage(
        pageCanvas,
        (canvas!.width - pageCanvas.width) / 2,
        (canvas!.height - pageCanvas.height) / 2
      );
    });
    context.globalAlpha = 1;
  }

  async function render() {
    if (!canvas || !document || !metadata) return;
    const epoch = ++renderEpoch;
    previewReady = false;
    rendering = true;
    drawing = false;
    dragStart = null;
    dragCurrent = null;
    try {
      renderedStackPages = [];
      canvas.getContext('2d')?.clearRect(0, 0, canvas.width, canvas.height);
      const targetPages = visiblePages().filter(
        (page) => !plan.deleted_pages.includes(page)
      );
      const pages = previewPages(targetPages);
      stackPreviewCounts = {
        rendered: pages.length,
        targeted: targetPages.length
      };
      if (!pages.length) {
        renderProgress = '';
        return;
      }
      const representative = pages.includes(selectedPage)
        ? selectedPage
        : pages[0];
      activePageIndex = representative;
      const first = await document.getPage(representative + 1);
      if (epoch !== renderEpoch) return;
      const baseViewport = first.getViewport({ scale: 1 });
      const isStack = pages.length > 1;
      const widest = Math.max(
        ...pages.map((index) => {
          const info = metadata!.pages[index];
          return info.rotation % 180 ? info.height : info.width;
        })
      );
      const scale = Math.min(
        isStack ? 0.5 : 1.6,
        840 / (isStack ? widest : baseViewport.width)
      );
      const viewport = first.getViewport({ scale });
      activeViewport = viewport;
      const dimensions = pages.map((index) => {
        const info = metadata!.pages[index];
        const rotated = info.rotation % 180;
        return {
          width: (rotated ? info.height : info.width) * scale,
          height: (rotated ? info.width : info.height) * scale
        };
      });
      canvas.width = Math.ceil(
        Math.max(...dimensions.map((item) => item.width))
      );
      canvas.height = Math.ceil(
        Math.max(...dimensions.map((item) => item.height))
      );
      activeOffset = {
        x: (canvas.width - viewport.width) / 2,
        y: (canvas.height - viewport.height) / 2
      };
      let drawn = 0;
      for (const pageIndex of pages) {
        if (epoch !== renderEpoch) return;
        const page = await document.getPage(pageIndex + 1);
        const pageViewport = page.getViewport({ scale });
        const offscreen = window.document.createElement('canvas');
        offscreen.width = Math.ceil(pageViewport.width);
        offscreen.height = Math.ceil(pageViewport.height);
        await page.render({
          canvas: offscreen,
          canvasContext: offscreen.getContext('2d')!,
          viewport: pageViewport
        }).promise;
        if (epoch !== renderEpoch) return;
        renderedStackPages = [...renderedStackPages, offscreen];
        compositeRenderedPages();
        drawn += 1;
        renderProgress = `${drawn} / ${pages.length}`;
        if (drawn % 4 === 0)
          await new Promise<void>((resolve) =>
            requestAnimationFrame(() => resolve())
          );
      }
      if (epoch === renderEpoch) {
        renderProgress = '';
        previewReady = true;
      }
    } catch (caught) {
      if (active && epoch === renderEpoch) {
        error = errorMessage(caught);
        renderProgress = '';
      }
    } finally {
      if (epoch === renderEpoch) rendering = false;
    }
  }

  function point(event: PointerEvent) {
    if (!canvas) return { x: 0, y: 0 };
    const activeCanvas = canvas;
    const bounds = activeCanvas.getBoundingClientRect();
    return {
      x: ((event.clientX - bounds.left) * activeCanvas.width) / bounds.width,
      y: ((event.clientY - bounds.top) * activeCanvas.height) / bounds.height
    };
  }

  function pointerDown(event: PointerEvent) {
    if (loading || !canvas || !previewReady) return;
    drawing = true;
    dragStart = point(event);
    dragCurrent = dragStart;
    canvas.setPointerCapture(event.pointerId);
  }

  function pointerMove(event: PointerEvent) {
    if (drawing) dragCurrent = point(event);
  }

  function pointerUp(event: PointerEvent) {
    if (!drawing || !dragStart || !dragCurrent || !metadata || !activeViewport)
      return;
    dragCurrent = point(event);
    drawing = false;
    if (
      Math.abs(dragCurrent.x - dragStart.x) < 5 ||
      Math.abs(dragCurrent.y - dragStart.y) < 5
    ) {
      dragStart = null;
      dragCurrent = null;
      return;
    }
    const [ax, ay] = activeViewport.convertToPdfPoint(
      dragStart.x - activeOffset.x,
      dragStart.y - activeOffset.y
    );
    const [bx, by] = activeViewport.convertToPdfPoint(
      dragCurrent.x - activeOffset.x,
      dragCurrent.y - activeOffset.y
    );
    const activeInfo = metadata.pages[activePageIndex];
    // A drag may reach past the edge of the page; keep the marked part on it.
    const clamp = (value: number) => Math.min(1, Math.max(0, value));
    const normalized = {
      x0: clamp(
        (Math.min(ax, bx) - activeInfo.media_box.x0) / activeInfo.width
      ),
      y0: clamp(
        (Math.min(ay, by) - activeInfo.media_box.y0) / activeInfo.height
      ),
      x1: clamp(
        (Math.max(ax, bx) - activeInfo.media_box.x0) / activeInfo.width
      ),
      y1: clamp(
        (Math.max(ay, by) - activeInfo.media_box.y0) / activeInfo.height
      )
    };
    if (normalized.x1 <= normalized.x0 || normalized.y1 <= normalized.y0) {
      dragStart = null;
      dragCurrent = null;
      return;
    }
    const targetIds = new Set(visiblePages());
    const targets = metadata.pages.filter((page) =>
      targetIds.has(page.original_page)
    );
    pushUndo();
    for (const page of targets) {
      const rect = {
        x0: page.media_box.x0 + normalized.x0 * page.width,
        y0: page.media_box.y0 + normalized.y0 * page.height,
        x1: page.media_box.x0 + normalized.x1 * page.width,
        y1: page.media_box.y0 + normalized.y1 * page.height
      };
      if (tool === 'crop') {
        plan.crops = [
          ...plan.crops.filter(
            (item) => item.original_page !== page.original_page
          ),
          { original_page: page.original_page, rect }
        ];
      } else {
        const color = [1, 3, 5].map(
          (offset) =>
            parseInt(whiteoutColor.slice(offset, offset + 2), 16) / 255
        );
        plan.whiteouts = [
          ...plan.whiteouts,
          { original_page: page.original_page, rect, color }
        ];
      }
    }
    // In facing-page stack modes, keep crop dimensions paired while each
    // side retains its own horizontal/vertical position.
    if (tool === 'crop' && (mode === 'left' || mode === 'right')) {
      const pairedSide = mode === 'left' ? 'right' : 'left';
      const widthRatio = normalized.x1 - normalized.x0;
      const heightRatio = normalized.y1 - normalized.y0;
      for (const page of metadata.pages.filter(
        (item) => item.side === pairedSide
      )) {
        const existing = plan.crops.find(
          (item) => item.original_page === page.original_page
        );
        if (!existing) continue;
        const centerX =
          ((existing.rect.x0 + existing.rect.x1) / 2 - page.media_box.x0) /
          page.width;
        const centerY =
          ((existing.rect.y0 + existing.rect.y1) / 2 - page.media_box.y0) /
          page.height;
        const x0 = Math.max(
          0,
          Math.min(1 - widthRatio, centerX - widthRatio / 2)
        );
        const y0 = Math.max(
          0,
          Math.min(1 - heightRatio, centerY - heightRatio / 2)
        );
        const rect = {
          x0: page.media_box.x0 + x0 * page.width,
          y0: page.media_box.y0 + y0 * page.height,
          x1: page.media_box.x0 + (x0 + widthRatio) * page.width,
          y1: page.media_box.y0 + (y0 + heightRatio) * page.height
        };
        plan.crops = [
          ...plan.crops.filter(
            (item) => item.original_page !== page.original_page
          ),
          { original_page: page.original_page, rect }
        ];
      }
    }
    dragStart = null;
    dragCurrent = null;
  }

  function toggleDelete(page: number) {
    pushUndo();
    plan.deleted_pages = plan.deleted_pages.includes(page)
      ? plan.deleted_pages.filter((item) => item !== page)
      : [...plan.deleted_pages, page].sort((a, b) => a - b);
    render();
  }

  function changeSide() {
    pushUndo();
    plan.first_page_side = plan.first_page_side === 'right' ? 'left' : 'right';
    render();
  }

  async function applyEdits() {
    if (applying || loading) return;
    const submitted = clone(plan);
    applying = true;
    error = '';
    resultMessage = '';
    try {
      const job = await pdfApi.apply(sessionId, {
        source_artifact_id: source.id,
        ...submitted
      });
      baseline = JSON.stringify(submitted);
      const action = pendingLeave;
      pendingLeave = null;
      action?.();
      resultMessage = `PDF edit job queued: ${job.id.slice(0, 8)}`;
    } catch (caught) {
      error = errorMessage(caught);
    } finally {
      applying = false;
    }
  }

  $effect(() => {
    void mode;
    void selectedPage;
    void fullStackPreview;
    if (document && metadata) void render();
  });
  $effect(() => {
    void opacity;
    compositeRenderedPages();
  });
  onMount(load);
</script>

<ReviewWorkspace
  closeLabel="Close PDF editor"
  titleId="pdf-editor-title"
  onclose={() => requestLeave()}
  busy={applying}
  maximized={true}
  bind:toolsOpen
  toolsTitle="Pages & tools"
  toolsSide="left"
>
  {#snippet header()}<div class="min-w-0 flex-1">
      <h2 id="pdf-editor-title" class="truncate text-lg font-semibold">
        {source.filename}
      </h2>
      <p class="muted mt-1 text-xs">
        PDF editor · {dirty ? 'Unapplied changes' : 'No unapplied changes'} · {mode}
        pages
      </p>
    </div>
    <button
      onclick={undo}
      disabled={applying || !undoStack.length}
      class="tool"
      aria-label="Undo PDF edit"><Undo2 size={16} /></button
    ><button
      onclick={redo}
      disabled={applying || !redoStack.length}
      class="tool"
      aria-label="Redo PDF edit"><Redo2 size={16} /></button
    ><button
      onclick={applyEdits}
      disabled={applying || loading || !dirty}
      class="btn btn-primary"
      ><Save size={16} />{applying ? 'Applying…' : 'Apply edits'}</button
    >{/snippet}
  {#snippet tools()}<fieldset disabled={applying} class="min-w-0 space-y-5">
      <details open>
        <summary class="text-sm font-semibold">Page and stack settings</summary>
        <div class="mt-3 space-y-3">
          <div
            class="flex flex-wrap items-center gap-1 rounded-xl border border-[var(--line)] p-1"
          >
            <button
              class:active={mode === 'all'}
              onclick={() => (mode = 'all')}
              class="tool"><Layers3 size={16} /> All</button
            ><button
              class:active={mode === 'left'}
              onclick={() => (mode = 'left')}
              class="tool"><SplitSquareHorizontal size={16} /> Left</button
            ><button
              class:active={mode === 'right'}
              onclick={() => (mode = 'right')}
              class="tool"><SplitSquareHorizontal size={16} /> Right</button
            ><button
              class:active={mode === 'single'}
              onclick={() => (mode = 'single')}
              class="tool">Single</button
            ><button
              class:active={mode === 'selection'}
              onclick={() => (mode = 'selection')}
              class="tool">Range</button
            >
          </div>
          <button onclick={changeSide} class="tool border border-[var(--line)]"
            >First page: {plan.first_page_side}</button
          >
          {#if targetPageCount > MAX_STACK_PREVIEW_PAGES}<button
              onclick={() => (fullStackPreview = !fullStackPreview)}
              class:active={fullStackPreview}
              class="tool border border-[var(--line)]"
              title={fullStackPreview
                ? 'Return to an evenly sampled stack preview'
                : `Render all ${targetPageCount} target pages in the preview`}
              >{fullStackPreview ? 'Fast stack' : 'Full stack'}</button
            >{/if}
          {#if tool === 'whiteout'}<label
              class="muted flex items-center gap-2 px-2 text-xs"
              >Color<input
                type="color"
                bind:value={whiteoutColor}
                class="size-7"
              /></label
            >{/if}{#if mode === 'selection'}<label
              class="muted flex items-center gap-2 px-2 text-xs"
              >Pages<input
                bind:value={pageSelection}
                oninput={render}
                placeholder="1-3, 7"
                class="input input-sm w-24"
              /></label
            >{/if}<label class="muted flex items-center gap-2 px-2 text-xs"
            >Stack opacity<input
              type="range"
              bind:value={opacity}
              min="0.05"
              max="0.5"
              step="0.01"
              class="w-24 accent-[var(--accent)]"
            /></label
          >
          <button
            class="btn btn-secondary"
            onclick={() => {
              toolsOpen = false;
              tourOpen = true;
            }}>PDF tour</button
          >
        </div>
      </details>
      <details open>
        <summary class="text-sm font-semibold">Pages</summary>
        <div class="mt-3">
          <div class="section-label mb-3 px-1">Pages</div>
          <div class="grid grid-cols-2 gap-2">
            {#each metadata?.pages ?? [] as page}<button
                onclick={() => {
                  selectedPage = page.original_page;
                  mode = 'single';
                }}
                class:selected={selectedPage === page.original_page}
                class:deleted={plan.deleted_pages.includes(page.original_page)}
                data-page-side={page.side}
                class="page-chip relative rounded-xl border border-[var(--line)] p-2 text-left"
                >{#if document}<PdfPageThumbnail
                    {document}
                    pageIndex={page.original_page}
                  />{/if}
                <div class="px-1 text-sm font-semibold">{page.page_number}</div>
                <div class="muted px-1 text-xs">{page.side}</div>
                <span
                  onclick={(event) => {
                    event.stopPropagation();
                    toggleDelete(page.original_page);
                  }}
                  onkeydown={(event) =>
                    event.key === 'Enter' && toggleDelete(page.original_page)}
                  role="button"
                  tabindex="0"
                  aria-label={`Delete page ${page.page_number}`}
                  class="absolute right-1.5 top-1.5 rounded-md bg-[var(--paper)]/80 p-1 hover:bg-[var(--danger-soft)]"
                  ><Trash2 size={13} /></span
                ></button
              >{/each}
          </div>
        </div>
      </details>
    </fieldset>{/snippet}
  {#snippet notices()}
    {#if error}<div
        class="mx-auto mb-4 max-w-3xl rounded-xl border border-[var(--danger)]/40 bg-[var(--danger-soft)] p-3 text-sm"
      >
        {error}
      </div>{/if}{#if resultMessage}<div
        class="mx-auto mb-4 flex max-w-3xl items-center gap-2 rounded-xl border border-[var(--success)]/40 bg-[var(--success-soft)] p-3 text-sm"
      >
        <Check size={16} />{resultMessage}
      </div>{/if}
  {/snippet}
  <main
    inert={applying}
    class="relative min-h-0 flex-1 overflow-auto bg-[color-mix(in_srgb,var(--paper)_88%,#000)] p-5"
  >
    <div
      class="sticky top-0 z-10 mx-auto mb-4 flex w-fit flex-wrap items-center gap-2 rounded-xl border border-[var(--line)] bg-[var(--paper-strong)]/95 p-2 shadow-lg backdrop-blur"
    >
      <button
        class:active={tool === 'crop'}
        onclick={() => (tool = 'crop')}
        class="tool"><Crop size={16} /> Crop</button
      ><button
        class:active={tool === 'whiteout'}
        onclick={() => (tool = 'whiteout')}
        class="tool"><Eraser size={16} /> Whiteout</button
      >
    </div>
    <div class="relative mx-auto w-fit shadow-2xl">
      <canvas
        bind:this={canvas}
        data-pdf-ready={previewReady}
        aria-busy={!previewReady}
        onpointerdown={pointerDown}
        onpointermove={pointerMove}
        onpointerup={pointerUp}
        class="block max-h-[calc(100vh-13rem)] max-w-full cursor-crosshair bg-white"
      ></canvas>{#if drawing && dragStart && dragCurrent}<div
          class:mask={tool === 'whiteout'}
          class="selection-box pointer-events-none absolute"
          style={`left:${(Math.min(dragStart.x, dragCurrent.x) / canvas.width) * 100}%;top:${(Math.min(dragStart.y, dragCurrent.y) / canvas.height) * 100}%;width:${(Math.abs(dragCurrent.x - dragStart.x) / canvas.width) * 100}%;height:${(Math.abs(dragCurrent.y - dragStart.y) / canvas.height) * 100}%`}
        ></div>{/if}{#if loading || rendering}<div
          class="absolute inset-0 grid place-items-center bg-[var(--paper)]/80"
        >
          <LoaderCircle class="animate-spin text-[var(--accent)]" size={28} />
        </div>{:else if renderProgress}<div
          class="absolute right-3 bottom-3 rounded-lg bg-black/70 px-2 py-1 text-xs text-white"
        >
          Stacking {renderProgress}
        </div>{/if}
    </div>
    <p class="muted mx-auto mt-4 max-w-2xl text-center text-xs">
      {#if stackPreviewCounts.targeted > stackPreviewCounts.rendered}<span
          class="mb-1 block font-semibold text-[var(--ink)]"
          >Fast preview uses {stackPreviewCounts.rendered} evenly spaced pages; edits
          still apply to all {stackPreviewCounts.targeted} target pages.</span
        >{/if}
      Draw on the stack to apply a synchronized {tool} to {mode === 'all'
        ? 'all pages'
        : mode === 'single'
          ? `page ${selectedPage + 1}`
          : `${mode} pages`}. Original pages are never overwritten.
    </p>
  </main>
  <GuidedTour tourId="pdf" steps={tourSteps} bind:open={tourOpen} />
</ReviewWorkspace>
{#if pendingLeave}<UnsavedChangesDialog
    onsave={applyEdits}
    ondiscard={() => {
      const action = pendingLeave;
      pendingLeave = null;
      action?.();
    }}
    oncancel={() => (pendingLeave = null)}
    busy={applying}
    {error}
    saveLabel="Apply edits"
    description="Applying edits queues a derived PDF. The original stays unchanged."
  />{/if}

<style>
  .tool {
    display: flex;
    align-items: center;
    gap: 0.4rem;
    border-radius: 0.6rem;
    padding: 0.5rem 0.7rem;
    font-size: 0.8125rem;
    font-weight: 650;
    color: var(--muted);
  }
  .tool:hover,
  .tool.active {
    color: var(--ink);
    background: var(--accent-soft);
  }
  .tool:disabled {
    opacity: 0.3;
  }
  .page-chip.selected {
    border-color: var(--accent);
    background: var(--accent-soft);
  }
  .page-chip.deleted {
    opacity: 0.35;
    text-decoration: line-through;
  }
  /* The page of a PDF stays white in the dark theme too, so these colours do not follow it. */
  .selection-box {
    border: 2px solid #7858a6;
    background: rgb(120 88 166 / 0.12);
  }
  .selection-box.mask {
    border-color: #b3261e;
    background: rgb(255 255 255 / 0.82);
  }
</style>
