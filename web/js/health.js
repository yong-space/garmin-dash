// A note above the charts when the data is stale (the API decides, from the sync's status file): the sync is failing
// (with its latest error), has stopped, or hasn't succeeded for over a day.

import { fetchHealth } from "./api.js";

const NOTE_CHARS = 300; // the most of an error shown in the note; the whole message is in its tooltip

const plural = (n, unit) => `${n} ${unit}${n === 1 ? "" : "s"}`;

/** A duration in milliseconds, roughly: "50 minutes", "3 hours", "2 days". */
export function ago(ms) {
  const minutes = Math.max(1, Math.round(ms / 60000));
  if (minutes < 120) return plural(minutes, "minute");
  const hours = Math.round(minutes / 60);
  return hours < 48 ? plural(hours, "hour") : plural(Math.round(hours / 24), "day");
}

/**
 * The note's text and whether it reports a failing sync, for /api/health's response; null when the data is fresh.
 * stale_reason (decided by the API): "never", "failing", "stopped" (the sync loop has gone quiet) or "old".
 */
export function syncNote(health, now = Date.now()) {
  if (!health.stale) return null;
  const s = health.sync || {};
  const since = (time) => `${ago(now - Date.parse(time))} ago`;
  const last = s.last_ok ? `last synced from Garmin ${since(s.last_ok)}` : "never synced from Garmin";
  if (health.stale_reason === "failing" && s.last_error) {
    const error = s.last_error.message;
    const short = error.length > NOTE_CHARS ? `${error.slice(0, NOTE_CHARS)}…` : error;
    return {
      text: `Data may be out of date: ${last}, and the last ${plural(s.failures_in_a_row, "sync")} failed: ${short}`,
      failing: true, error,
    };
  }
  if (health.stale_reason === "stopped") {
    const check = s.last_check || s.last_ok;
    return { text: `Data may be out of date: the Garmin sync has been silent for ${ago(now - Date.parse(check))} (${last}).`,
             failing: true };
  }
  return { text: `Data may be out of date: ${last}.`, failing: false };
}

/** Fill `el` with the note, if the data is stale; otherwise leave it hidden. */
export async function showSyncNote(el) {
  let health;
  try {
    health = await fetchHealth();
  } catch {
    return; // the API is unreachable: the charts' own error says so
  }
  const note = syncNote(health);
  if (!note) return;
  el.textContent = note.text;
  el.title = note.error || "";
  el.classList.toggle("error", note.failing);
  el.hidden = false;
}
