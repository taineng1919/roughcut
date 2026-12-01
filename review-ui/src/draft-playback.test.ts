import { describe, expect, it } from "vitest";

import {
  DraftPlaybackQueue,
  buildPlaybackSegments,
  formatPlaybackPause,
} from "./draft-playback";
import type { ResolvedSelectionRef, SourceExcerptBlock } from "./workflow-types";

function ref(
  sourceId: string,
  segmentId: string,
  startTicks: number,
  endTicks: number,
): ResolvedSelectionRef {
  return {
    source_id: sourceId,
    transcript_version_id: `tr_${sourceId}`,
    segment_id: segmentId,
    start_ticks: startTicks,
    end_ticks: endTicks,
    canonical_text: segmentId,
  };
}

describe("ordered draft playback", () => {
  it("groups only touching refs and preserves cross-source manuscript order", () => {
    const segments = buildPlaybackSegments([
      ref("src_a", "a1", 0, 10),
      ref("src_a", "a2", 10, 20),
      ref("src_b", "b1", 100, 120),
      ref("src_a", "a3", 40, 50),
    ]);

    expect(segments).toEqual([
      {
        sourceId: "src_a",
        startTicks: 0,
        endTicks: 20,
        refCount: 2,
      },
      {
        sourceId: "src_b",
        startTicks: 100,
        endTicks: 120,
        refCount: 1,
      },
      {
        sourceId: "src_a",
        startTicks: 40,
        endTicks: 50,
        refCount: 1,
      },
    ]);
  });

  it("advances deterministically without treating compound refs as one media range", () => {
    const queue = new DraftPlaybackQueue();
    queue.replace([
      ref("src_a", "a1", 0, 10),
      ref("src_b", "b1", 20, 30),
    ]);

    expect(queue.current?.sourceId).toBe("src_a");
    expect(queue.advance()?.sourceId).toBe("src_b");
    expect(queue.advance()).toBeNull();
    expect(queue.finished).toBe(true);
  });
});

it("auditions the approved 40 ms pause and leaves other refs as separate cuts", () => {
  const queue = new DraftPlaybackQueue();
  queue.replaceDraft([{
    block_id: "sentence",
    kind: "source_excerpt",
    canonical_text: "第一句\n嗯\n第二句",
    refs: [
      ref("main", "first", 0, 120_000),
      ref("main", "pause", 124_800, 240_000),
      ref("main", "second", 360_000, 480_000),
    ],
    continuous_ranges: [{
      version: 1, first_ref: 0, ref_count: 2, start_ticks: 0, end_ticks: 240_000,
    }],
  }]);
  expect(queue.current).toEqual({
    sourceId: "main", startTicks: 0, endTicks: 240_000, refCount: 2, includedGapTicks: 4_800,
  });
  expect(queue.advance()?.startTicks).toBe(360_000);
  expect(queue.advance()).toBeNull();
});

it("preserves the selected approved pause and the clipped audition endpoints", () => {
  const first = ref("main", "first", 0, 120_000);
  const second = ref("main", "second", 124_800, 240_000);
  const approved: SourceExcerptBlock = {
    block_id: "approved",
    kind: "source_excerpt",
    canonical_text: "第一句。第二句。",
    refs: [first, second],
    continuous_ranges: [{
      version: 1, first_ref: 0, ref_count: 2, start_ticks: 0, end_ticks: 240_000,
    }],
  };
  const repeat = { ...approved, block_id: "repeat", continuous_ranges: [] };
  const clipped = [{ ...first, start_ticks: 12_000 }, { ...second, end_ticks: 228_000 }];
  const queue = new DraftPlaybackQueue();
  queue.replace(clipped, { blockIds: ["approved", "approved"], blocks: [approved, repeat] });
  expect(queue.all).toEqual([{
    sourceId: "main", startTicks: 12_000, endTicks: 228_000, refCount: 2, includedGapTicks: 4_800,
  }]);
  queue.replace(clipped, { blockIds: ["repeat", "repeat"], blocks: [approved, repeat] });
  expect(queue.all).toHaveLength(2);
  queue.replace(clipped, { blockIds: ["approved", "repeat"], blocks: [approved, repeat] });
  expect(queue.all).toHaveLength(2);
  queue.replace(clipped);
  expect(queue.all).toHaveLength(2);
});

it("formats fractional milliseconds without an unbounded decimal", () => {
  expect(formatPlaybackPause(400)).toBe(" · 含停顿 3.33 毫秒");
  expect(formatPlaybackPause(4_800)).toBe(" · 含停顿 40 毫秒");
  expect(formatPlaybackPause(0)).toBe("");
});
