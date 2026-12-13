import assert from "node:assert/strict";
import test from "node:test";
import { filterKey, matchingParts, stageFilters, subtitleFilters } from "../src/lib/mediaStatus.ts";

const idle = {
  path: "movie-pt1.mp4", translation_stages: [], publication_status: "none",
};
const transcribed = { ...idle, path: "movie-pt2.mp4", latest_transcription_job_state: "done" };
const draft = {
  ...transcribed, path: "movie-pt3.mp4",
  translation_stages: [{ phase: "draft_translation", state: "done" }],
  unpublished_job_id: "draft",
};
const reviewed = {
  ...draft, path: "movie-pt4.mp4", publication_status: "published",
  translation_stages: [...draft.translation_stages, { phase: "review_translation", state: "done" }],
  unpublished_job_id: null, has_system_subtitle: true, has_subtitle: true,
};

test("multipart filters apply together to each selectable file", () => {
  const file = { parts: [idle, transcribed, draft, reviewed] };
  assert.deepEqual(matchingParts(file, "idle", "published"), []);
  assert.deepEqual(matchingParts(file, "transcribed", "none"), [transcribed]);
  assert.deepEqual(matchingParts(file, "draft_translation", "unpublished"), [draft]);
  assert.deepEqual(matchingParts(file, "review_translation", "system"), [reviewed]);
  assert.deepEqual(matchingParts(file, "all", "none"), [idle, transcribed]);
});

test("a missing file stays distinct from a never-published result", () => {
  const part = { ...reviewed, publication_status: "missing", has_system_subtitle: false, has_subtitle: false };
  assert.deepEqual(matchingParts(part, "all", "missing"), [part]);
  assert.deepEqual(matchingParts(part, "all", "none"), []);
  assert.deepEqual(matchingParts(part, "all", "unpublished"), []);
});

test("external review has its own state while published files remain", () => {
  for (const [state, stage] of [
    ["waiting", "active"], ["running", "active"], ["failed", "interrupted"],
    ["paused", "interrupted"], ["blocked", "interrupted"], ["stopped", "interrupted"],
    ["done", "external_review"],
  ]) {
    const part = {
      ...reviewed,
      translation_stages: [...reviewed.translation_stages, { phase: "external_review", state }],
      unpublished_job_id: state === "done" ? "review" : null,
    };
    assert.deepEqual(matchingParts(part, stage, "published"), [part]);
    assert.deepEqual(matchingParts(part, "review_translation", "all"), []);
    assert.equal(matchingParts(part, "all", "unpublished").length, Number(state === "done"));
  }
});

test("query filters accept only known values", () => {
  assert.equal(filterKey(stageFilters, null), "all");
  assert.equal(filterKey(stageFilters, "constructor"), "all");
  assert.equal(filterKey(subtitleFilters, "missing"), "missing");
  assert.equal(filterKey(subtitleFilters, "invalid"), "all");
});
