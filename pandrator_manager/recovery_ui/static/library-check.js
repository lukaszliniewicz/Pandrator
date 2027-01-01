import { requestJson } from "./request.js";
import { byId, setText, updateButton } from "./dom.js";

/**
 * @typedef {{
 *   running: boolean,
 *   finished_at: string | null,
 *   estimated_percent: number | null,
 *   result: { status?: string, quick_check?: string[], message?: string } | null,
 *   last_check?: LibraryCheck | null,
 * }} LibraryCheck
 */

const LOOK_AGAIN_MS = 2_000;
/** @type {ReturnType<typeof setTimeout> | undefined} */
let timer;
/** A check that was started makes an answer that was asked for before it old. */
let started = 0;

/** @param {LibraryCheck} check */
function outcome(check) {
  const { result, finished_at: at } = check;
  const when = at
    ? new Date(at).toLocaleString([], { dateStyle: "long", timeStyle: "short" })
    : "";
  switch (result?.status) {
    case "ok":
      return `No damage found on ${when}.`;
    case "missing":
      return "There is no library yet.";
    case "stopped":
      return "The last check was stopped before it was through.";
    case undefined:
      return "Not read through yet. This takes some minutes with a large library, and Pandrator goes on working meanwhile.";
  }
  const found = (result?.quick_check || []).filter((line) => line !== "ok");
  return found.length
    ? `Damage found on ${when}: ${found[0]} Keep your backups, and save a report for support.`
    : `It could not be read on ${when}. ${result?.message || ""}`.trim();
}

/** @param {LibraryCheck} answer */
function render(answer) {
  // The Manager was started again since; what it found then still holds.
  const check =
    !answer.running && !answer.result && answer.last_check
      ? answer.last_check
      : answer;
  const percent = check.estimated_percent;
  const progress = byId("library-check-progress");
  progress.classList.toggle("hidden", !check.running);
  if (percent) progress.value = percent / 100;
  else progress.removeAttribute("value");
  setText(
    byId("library-check-status"),
    check.running ? "Reading the whole library…" : outcome(check),
  );
  byId("library-check-status").classList.toggle(
    "problem",
    !check.running && ["damaged", "error"].includes(check.result?.status || ""),
  );
  updateButton(byId("check-library"), {
    label: check.running ? "Checking…" : "Check the library",
    disabled: check.running,
  });
  clearTimeout(timer);
  if (check.running)
    // A hidden page does not ask; it does again when it is shown.
    timer = setTimeout(() => {
      if (!document.hidden) void readLibraryCheck();
    }, LOOK_AGAIN_MS);
}

export async function readLibraryCheck() {
  const asked = started;
  try {
    const check = await requestJson("/v1/doctor/library");
    if (asked === started) render(check);
  } catch {
    if (asked !== started) return;
    // The Manager is away for a moment; the button asks again.
    clearTimeout(timer);
    updateButton(byId("check-library"), { disabled: false });
  }
}

export async function checkLibrary() {
  started += 1;
  try {
    render(await requestJson("/v1/doctor/library", { method: "POST" }));
  } catch (error) {
    setText(byId("library-check-status"), error.message);
  }
}
