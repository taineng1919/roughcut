import type { ContentDraftBlock, ResolvedSelectionRef } from "./workflow-types";

export interface DraftPlaybackSegment {
  sourceId: string;
  startTicks: number;
  endTicks: number;
  refCount: number;
  includedGapTicks?: number;
}

export function buildPlaybackSegments(
  refs: readonly ResolvedSelectionRef[],
): DraftPlaybackSegment[] {
  const segments: DraftPlaybackSegment[] = [];
  for (const ref of refs) {
    const previous = segments.at(-1);
    if (
      previous !== undefined
      && previous.sourceId === ref.source_id
      && ref.start_ticks <= previous.endTicks
    ) {
      previous.endTicks = Math.max(previous.endTicks, ref.end_ticks);
      previous.refCount += 1;
    } else {
      segments.push({
        sourceId: ref.source_id,
        startTicks: ref.start_ticks,
        endTicks: ref.end_ticks,
        refCount: 1,
      });
    }
  }
  return segments;
}

export function buildDraftPlaybackSegments(
  blocks: readonly ContentDraftBlock[],
): DraftPlaybackSegment[] {
  const segments: DraftPlaybackSegment[] = [];
  for (const block of blocks) {
    if (block.kind === "section_title") continue;
    const refs = block.kind === "source_excerpt" ? block.refs : block.recorded_refs;
    const ranges = new Map(
      (block.kind === "source_excerpt" ? block.continuous_ranges ?? [] : [])
        .map((range) => [range.first_ref, range]),
    );
    for (let index = 0; index < refs.length;) {
      const ref = refs[index];
      const range = ranges.get(index);
      const count = range?.ref_count ?? 1;
      const startTicks = range?.start_ticks ?? ref.start_ticks;
      const endTicks = range?.end_ticks ?? ref.end_ticks;
      let includedGapTicks = 0;
      for (let cursor = index + 1; cursor < index + count; cursor++) {
        includedGapTicks += Math.max(0, refs[cursor].start_ticks - refs[cursor - 1].end_ticks);
      }
      segments.push({ sourceId: ref.source_id, startTicks, endTicks, refCount: count, includedGapTicks });
      index += count;
    }
  }
  return segments;
}

export class DraftPlaybackQueue {
  private segments: DraftPlaybackSegment[] = [];
  private index = 0;

  get current(): DraftPlaybackSegment | null {
    return this.segments[this.index] ?? null;
  }

  get all(): readonly DraftPlaybackSegment[] {
    return this.segments;
  }

  get currentIndex(): number {
    return this.index;
  }

  get finished(): boolean {
    return this.segments.length > 0 && this.index >= this.segments.length;
  }

  replace(refs: readonly ResolvedSelectionRef[]): void {
    this.segments = buildPlaybackSegments(refs);
    this.index = 0;
  }

  replaceDraft(blocks: readonly ContentDraftBlock[]): void {
    this.segments = buildDraftPlaybackSegments(blocks);
    this.index = 0;
  }

  advance(): DraftPlaybackSegment | null {
    this.index += 1;
    return this.current;
  }

  reset(): void {
    this.segments = [];
    this.index = 0;
  }
}
