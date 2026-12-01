import type {
  ContentDraftBlock, ResolvedSelectionRef,
} from "./workflow-types";

interface DraftPlaybackSelection {
  blockIds: readonly (string | undefined)[];
  blocks: readonly ContentDraftBlock[];
}

export interface DraftPlaybackSegment {
  sourceId: string;
  startTicks: number;
  endTicks: number;
  refCount: number;
  includedGapTicks?: number;
}

export function buildPlaybackSegments(
  refs: readonly ResolvedSelectionRef[],
  draft?: DraftPlaybackSelection,
): DraftPlaybackSegment[] {
  const segments: DraftPlaybackSegment[] = [];
  // The server returns one ref per selected display run, in display order.
  const blockIds = draft?.blockIds.length === refs.length ? draft.blockIds : [];
  for (const [index, ref] of refs.entries()) {
    const previous = segments.at(-1);
    const gap = ref.start_ticks - (previous?.endTicks ?? ref.start_ticks);
    const blockId = blockIds[index];
    const block = gap > 0 && blockId !== undefined && blockId === blockIds[index - 1]
      ? draft?.blocks.find((item) => item.block_id === blockId)
      : undefined;
    let approvedPause = false;
    if (block?.kind === "source_excerpt" && block.continuous_ranges) {
      const left = block.refs.findIndex((original) => original.end_ticks === previous?.endTicks);
      approvedPause = block.refs[left + 1]?.start_ticks === ref.start_ticks
        && block.continuous_ranges.some(({ first_ref, ref_count }) =>
          first_ref <= left && left + 1 < first_ref + ref_count,
        );
    }
    if (
      previous !== undefined
      && previous.sourceId === ref.source_id
      && (gap <= 0 || approvedPause)
    ) {
      previous.endTicks = Math.max(previous.endTicks, ref.end_ticks);
      previous.refCount += 1;
      if (approvedPause) previous.includedGapTicks = (previous.includedGapTicks ?? 0) + gap;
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

export function formatPlaybackPause(ticks: number): string {
  return ticks > 0 ? ` · 含停顿 ${Number((ticks / 120).toFixed(2))} 毫秒` : "";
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

  replace(refs: readonly ResolvedSelectionRef[], draft?: DraftPlaybackSelection): void {
    this.segments = buildPlaybackSegments(refs, draft);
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
