(() => {
  'use strict';

  const PAGE_SIZE = 200;
  const DEFAULT_SPEAKER_CLASS = 'sx';

  const $ = id => document.getElementById(id);

  const SOURCES = Array.isArray(DATA.sources) ? DATA.sources : [];
  const PARAGRAPHS = Array.isArray(DATA.paragraphs) ? DATA.paragraphs : [];
  const SOURCES_BY_ID = new Map(SOURCES.map(s => [s.source_id, s]));
  const PARAGRAPHS_BY_ID = new Map(PARAGRAPHS.map(p => [p.paragraph_id, p]));

  // Speaker color mapping (matching review_app.js c0..c5 palette)
  const SPEAKER_ORDER = [];
  const SPEAKER_SET = new Set();
  for (const p of PARAGRAPHS) {
    const spk = String(p.speaker || '').trim();
    if (spk && !SPEAKER_SET.has(spk)) {
      SPEAKER_SET.add(spk);
      SPEAKER_ORDER.push(spk);
    }
  }
  const SPEAKER_COLOR = new Map();
  SPEAKER_ORDER.forEach((spk, idx) => {
    SPEAKER_COLOR.set(spk, `c${idx % 6}`);
  });

  // UI & runtime state
  let activeSourceId = SOURCES.length ? SOURCES[0].source_id : '__all__';
  let sourceBeforeSearch = '';
  let adoptFilter = 'all'; // all | unadopted | partial | adopted
  let speakerFilter = 'all';
  let searchQuery = '';
  let searchComposing = false;
  let searchTimer = null;
  let visibleLimit = PAGE_SIZE;
  let targetParagraphId = null;
  let copiedParagraphIds = new Set();
  let copiedSegmentIds = new Set();

  // Online server / audio state
  let isOnline = false;
  let audioEnabled = false;
  let serverTranscriptsSha12 = '';
  let localSnapshotSha12 = '';
  let staleServer = false;
  let internalCopyInProgress = false;
  let activeSelectionResolved = null;
  let lastToastTimer = null;

  // Audio playback state
  let audioEl = null;
  let audioObjectUrl = null;
  let audioState = {
    activeKey: '',
    sourceId: '',
    segFrom: '',
    segTo: '',
    paragraphId: '',
    label: '',
    clipStart: 0,
    clipEnd: 0,
    coreStart: 0,
    coreEnd: 0,
    effectiveEnd: 0,
    truncated: false,
    playing: false,
  };
  let audioRequestSeq = 0;

  // ---------- Pure helpers (VM-testable) ----------
  function escCss(s) {
    if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') return CSS.escape(String(s));
    return String(s).replace(/["\\]/g, '\\$&');
  }

  function escHtml(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fmtTc(sec) {
    const v = Math.max(0, Number(sec) || 0);
    const totalTenths = Math.round(v * 10);
    const tenths = totalTenths % 10;
    const totalSec = Math.floor(totalTenths / 10);
    const s = totalSec % 60;
    const totalMin = Math.floor(totalSec / 60);
    const m = totalMin % 60;
    const h = Math.floor(totalMin / 60);
    const pad = n => String(n).padStart(2, '0');
    if (h > 0) return `${pad(h)}:${pad(m)}:${pad(s)}.${tenths}`;
    return `${pad(m)}:${pad(s)}.${tenths}`;
  }

  function fmtShortDur(sec) {
    const v = Math.max(0, Number(sec) || 0);
    if (v < 60) return `${v.toFixed(1)}s`;
    const m = Math.floor(v / 60);
    const s = Math.round(v % 60);
    return `${m}m${String(s).padStart(2, '0')}s`;
  }

  function fmtClock(sec) {
    const v = Math.max(0, Math.floor(Number(sec) || 0));
    const m = Math.floor(v / 60);
    const s = v % 60;
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }

  function cpLen(str) {
    return Array.from(String(str || '')).length;
  }

  function utf16ToCodePoints(str, utf16Off) {
    const s = String(str || '');
    const clamped = Math.max(0, Math.min(s.length, Number(utf16Off) || 0));
    return Array.from(s.slice(0, clamped)).length;
  }

  function codePointSlice(str, startCp, endCp) {
    return Array.from(String(str || '')).slice(startCp, endCp).join('');
  }

  function findCodePointOccurrences(text, quote) {
    if (!quote) return [];
    const cpText = Array.from(String(text || ''));
    const cpQuote = Array.from(String(quote || ''));
    const n = cpText.length;
    const m = cpQuote.length;
    if (!m || m > n) return [];
    const out = [];
    for (let i = 0; i <= n - m; i++) {
      let ok = true;
      for (let j = 0; j < m; j++) {
        if (cpText[i + j] !== cpQuote[j]) {
          ok = false;
          break;
        }
      }
      if (ok) out.push(i);
    }
    return out;
  }

  function trimCodePointSpan(fullText, startCp, endCp) {
    const raw = codePointSlice(fullText, startCp, endCp);
    if (!raw) return null;
    const leadMatch = raw.match(/^\s+/);
    const trailMatch = raw.match(/\s+$/);
    const leadCp = leadMatch ? cpLen(leadMatch[0]) : 0;
    const trailCp = trailMatch ? cpLen(trailMatch[0]) : 0;
    const ns = startCp + leadCp;
    const ne = endCp - trailCp;
    if (ne <= ns) return null;
    return { startCp: ns, endCp: ne, text: codePointSlice(fullText, ns, ne) };
  }

  function spkCls(speaker) {
    return SPEAKER_COLOR.get(String(speaker || '').trim()) || DEFAULT_SPEAKER_CLASS;
  }

  function parseDeepLinkHash(hashStr) {
    const raw = String(hashStr || '').replace(/^#/, '');
    if (!raw) return null;
    const params = new URLSearchParams(raw);
    const src = (params.get('src') || '').trim();
    const tRaw = params.get('t');
    const t = tRaw !== null && tRaw !== '' && !Number.isNaN(Number(tRaw)) ? Number(tRaw) : null;
    const entry = (params.get('entry') || '').trim();
    const pid = (params.get('pid') || '').trim();
    if (!src && t === null && !entry && !pid) return null;
    return { src, t, entry, pid };
  }

  function checkSelectionAdjacency(parts) {
    if (!Array.isArray(parts) || !parts.length) {
      return { ok: false, error: '未选中有效同期声内容' };
    }
    const firstSource = parts[0].paragraph.source_id;
    for (let i = 1; i < parts.length; i++) {
      if (parts[i].paragraph.source_id !== firstSource) {
        return { ok: false, error: '不支持跨不同素材合并复制或试听，请在单个素材内划选' };
      }
      if (Number(parts[i].paragraph.index) !== Number(parts[i - 1].paragraph.index) + 1) {
        return { ok: false, error: '当前筛选隐藏了中间段落，请先取消筛选或逐段复制/试听' };
      }
    }
    return { ok: true };
  }

  function formatTranscriptCitation(parts, meta) {
    const adj = checkSelectionAdjacency(parts);
    if (!adj.ok) return adj;

    const firstP = parts[0].paragraph;
    const lastP = parts[parts.length - 1].paragraph;
    const srcObj = SOURCES_BY_ID.get(firstP.source_id) || {};
    const srcName = firstP.source_display_name || srcObj.display_name || firstP.source_id;
    const tvId = firstP.transcript_version_id || srcObj.transcript_version_id || '';
    const vh = String((meta && meta.view_hash) || DATA.view_hash || '').trim();
    const vh12 = vh ? vh.slice(0, 12) : '';

    const touchedSegs = [];
    const pLocators = [];
    const speakers = [];
    const speakerSeen = new Set();
    const quoteLines = [];
    let hasSubSegmentCut = false;
    let isAnyPartial = false;

    for (const part of parts) {
      const p = part.paragraph;
      const totalCp = cpLen(p.text);
      const isFull = part.startCp === 0 && part.endCp === totalCp;
      if (!isFull) isAnyPartial = true;

      if (p.speaker && !speakerSeen.has(p.speaker)) {
        speakerSeen.add(p.speaker);
        speakers.push(p.speaker);
      }

      const segs = Array.isArray(p.segments) ? p.segments : [];
      const pTouched = segs.filter(s => s.char_end > part.startCp && s.char_start < part.endCp);
      const effectiveSegs = pTouched.length ? pTouched : segs;
      for (const s of effectiveSegs) {
        touchedSegs.push(s);
        if (!isFull && (part.startCp > s.char_start && part.startCp < s.char_end || part.endCp > s.char_start && part.endCp < s.char_end)) {
          hasSubSegmentCut = true;
        }
      }

      if (isFull) {
        pLocators.push(`p=${p.paragraph_id}`);
      } else {
        const occs = findCodePointOccurrences(p.text, part.text);
        const occIdx = occs.indexOf(part.startCp);
        const occSuffix = occs.length > 1 && occIdx >= 0 ? `#${occIdx}` : '';
        pLocators.push(`p=${p.paragraph_id}[${part.startCp}:${part.endCp}]${occSuffix}`);
      }
      quoteLines.push(part.text);
    }

    const firstSeg = touchedSegs[0] || null;
    const lastSeg = touchedSegs[touchedSegs.length - 1] || null;
    const startSec = firstSeg ? firstSeg.start_sec : firstP.start_sec;
    const endSec = lastSeg ? lastSeg.end_sec : lastP.end_sec;
    const tcRange = `${fmtTc(startSec)}–${fmtTc(endSec)}`;
    const segRange = firstSeg && lastSeg
      ? (firstSeg.segment_id === lastSeg.segment_id ? firstSeg.segment_id : `${firstSeg.segment_id}..${lastSeg.segment_id}`)
      : '';

    const headFields = ['引用同期声', srcName, tcRange, speakers.join(' / ') || '未映射人物'];
    if (parts.length > 1) {
      headFields.push(`跨${parts.length}段`);
    } else if (isAnyPartial) {
      headFields.push(hasSubSegmentCut ? '句内节选' : '段内节选');
    }

    const locFields = [pLocators.join(','), `src=${firstP.source_id}`];
    if (tvId) locFields.push(`tv=${tvId}`);
    if (segRange) locFields.push(`seg=${segRange}`);
    if (vh12) locFields.push(`vh=${vh12}`);

    const quoteBody = quoteLines.join('\n');
    const citation = `【${headFields.join('｜')}】（定位：${locFields.join('｜')}）「${quoteBody}」`;

    return {
      ok: true,
      citation,
      sourceId: firstP.source_id,
      paragraphIds: parts.map(x => x.paragraph.paragraph_id),
      segmentIds: touchedSegs.map(s => s.segment_id),
      segFrom: firstSeg ? firstSeg.segment_id : '',
      segTo: lastSeg ? lastSeg.segment_id : '',
      startSec,
      endSec,
      label: `${srcName} · ${firstP.display_number}${parts.length > 1 ? `–${lastP.display_number}` : ''} · ${tcRange}`,
    };
  }

  function buildFullParagraphSelection(paragraph) {
    if (!paragraph) return null;
    const total = cpLen(paragraph.text);
    if (total <= 0) return null;
    return formatTranscriptCitation(
      [{ paragraph, startCp: 0, endCp: total, text: paragraph.text }],
      DATA
    );
  }

  function buildTranscriptAudioUrl(sourceId, segFrom, segTo) {
    const qs = new URLSearchParams();
    qs.set('kind', 'transcript');
    qs.set('package_id', String(DATA.package_id || ''));
    const v = serverTranscriptsSha12 || localSnapshotSha12;
    if (v) qs.set('v', v);
    qs.set('src', String(sourceId || ''));
    qs.set('seg_from', String(segFrom || ''));
    qs.set('seg_to', String(segTo || ''));
    return `/api/audio?${qs.toString()}`;
  }

  function resolveDomSelection(sel, listEl) {
    if (!sel || typeof sel.rangeCount !== 'number' || sel.rangeCount < 1) return null;
    const range = typeof sel.getRangeAt === 'function' ? sel.getRangeAt(0) : null;
    if (!range || range.collapsed) return null;
    if (!listEl || typeof document.createTreeWalker !== 'function' || typeof document.createRange !== 'function') {
      return null;
    }
    const toEl = n => (n ? (n.nodeType === 1 ? n : n.parentElement) : null);
    const sEl = toEl(range.startContainer);
    const eEl = toEl(range.endContainer);
    if (!sEl || !eEl) return null;
    if (!listEl.contains(sEl) && !listEl.contains(eEl)) return null;

    const paraEls = Array.from(listEl.querySelectorAll('.tr-para[data-pid]'));
    const clipped = document.createRange();
    const parts = [];

    for (const pEl of paraEls) {
      const pid = pEl.dataset.pid;
      const paragraph = PARAGRAPHS_BY_ID.get(pid);
      if (!paragraph) continue;
      const textEl = pEl.querySelector('.tr-p-text');
      if (!textEl) continue;

      // Fast reject paragraph completely outside selection range
      try {
        clipped.selectNodeContents(textEl);
        if (range.compareBoundaryPoints(Range.START_TO_END, clipped) <= 0) break;
        if (range.compareBoundaryPoints(Range.END_TO_START, clipped) >= 0) continue;
      } catch (_) {
        continue;
      }

      let paraMinCp = null;
      let paraMaxCp = null;
      const segEls = Array.from(textEl.querySelectorAll('.tr-seg[data-char-start]'));
      for (const segEl of segEls) {
        const segBaseCp = Number(segEl.dataset.charStart);
        let cursorCp = segBaseCp;
        const walker = document.createTreeWalker(segEl, NodeFilter.SHOW_TEXT);
        let tn = walker.nextNode();
        while (tn) {
          const val = tn.nodeValue || '';
          const valCp = cpLen(val);
          if (val.length > 0) {
            let cmpSE = 1;
            let cmpES = -1;
            let cmpSS = 0;
            let cmpEE = 0;
            let cmpOk = true;
            try {
              clipped.selectNodeContents(tn);
              cmpSE = range.compareBoundaryPoints(Range.START_TO_END, clipped);
              if (cmpSE <= 0) break;
              cmpES = range.compareBoundaryPoints(Range.END_TO_START, clipped);
              if (cmpES >= 0) {
                cursorCp += valCp;
                tn = walker.nextNode();
                continue;
              }
              cmpSS = range.compareBoundaryPoints(Range.START_TO_START, clipped);
              cmpEE = range.compareBoundaryPoints(Range.END_TO_END, clipped);
            } catch (_) {
              cmpOk = false;
            }
            if (cmpOk) {
              const localStartUtf16 = cmpSS > 0 && range.startContainer === tn ? range.startOffset : 0;
              const localEndUtf16 = cmpEE < 0 && range.endContainer === tn ? range.endOffset : val.length;
              const hitStartCp = cursorCp + utf16ToCodePoints(val, localStartUtf16);
              const hitEndCp = cursorCp + utf16ToCodePoints(val, localEndUtf16);
              if (hitEndCp > hitStartCp) {
                if (paraMinCp === null || hitStartCp < paraMinCp) paraMinCp = hitStartCp;
                if (paraMaxCp === null || hitEndCp > paraMaxCp) paraMaxCp = hitEndCp;
              }
            }
          }
          cursorCp += valCp;
          tn = walker.nextNode();
        }
      }

      if (paraMinCp !== null && paraMaxCp !== null && paraMaxCp > paraMinCp) {
        const trimmed = trimCodePointSpan(paragraph.text, paraMinCp, paraMaxCp);
        if (trimmed) {
          parts.push({ paragraph, startCp: trimmed.startCp, endCp: trimmed.endCp, text: trimmed.text });
        }
      }
    }

    if (!parts.length) return null;
    const formatted = formatTranscriptCitation(parts, DATA);
    formatted.rangeRect = typeof range.getBoundingClientRect === 'function' ? range.getBoundingClientRect() : null;
    return formatted;
  }

  // ---------- Filtering & search ----------
  function matchesFilters(p, ignoreSource) {
    if (!ignoreSource && activeSourceId !== '__all__' && p.source_id !== activeSourceId) return false;
    if (adoptFilter !== 'all' && p.adoption_status !== adoptFilter) return false;
    if (speakerFilter !== 'all' && p.speaker !== speakerFilter) return false;
    const q = searchQuery.trim().toLowerCase();
    if (q) {
      const hay = `${p.text || ''}\n${p.speaker || ''}\n${p.source_display_name || ''}\n${p.display_number || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  }

  function highlightText(text, query) {
    const raw = String(text || '');
    const q = String(query || '').trim();
    if (!q) return escHtml(raw);
    const low = raw.toLowerCase();
    const ql = q.toLowerCase();
    let idx = 0;
    let out = '';
    while (idx < raw.length) {
      const hit = low.indexOf(ql, idx);
      if (hit < 0) {
        out += escHtml(raw.slice(idx));
        break;
      }
      if (hit > idx) out += escHtml(raw.slice(idx, hit));
      out += `<mark class="hl">${escHtml(raw.slice(hit, hit + q.length))}</mark>`;
      idx = hit + q.length;
    }
    return out;
  }

  // ---------- Rendering ----------
  function showToast(msg, durationMs) {
    const t = $('trToast');
    const txt = $('trToastText');
    if (!t || !txt) return;
    txt.textContent = msg;
    t.classList.add('show');
    if (lastToastTimer) clearTimeout(lastToastTimer);
    lastToastTimer = setTimeout(() => {
      t.classList.remove('show');
    }, durationMs || 2600);
  }

  function renderHeader() {
    const titleEl = $('trTitle');
    const verEl = $('trVersion');
    const metaEl = $('trMetaSummary');
    if (titleEl) titleEl.textContent = DATA.title || '全部同期声';
    if (verEl) verEl.textContent = DATA.version_badge ? `· ${DATA.version_badge}` : '';
    const adoptedCount = PARAGRAPHS.filter(p => p.adoption_status === 'adopted').length;
    const partialCount = PARAGRAPHS.filter(p => p.adoption_status === 'partial').length;
    if (metaEl) {
      metaEl.textContent = `${SOURCES.length} 个素材 · ${PARAGRAPHS.length} 段（已用 ${adoptedCount} / 部分 ${partialCount}）`;
    }
  }

  function renderOnlineStatus() {
    const meta = $('trMeta');
    const modeText = $('trModeText');
    const dlLink = $('trDownloadLink');
    const staleBanner = $('trStaleBanner');
    if (staleServer) {
      if (meta) { meta.className = 'hmeta warn'; }
      if (modeText) modeText.textContent = '台本已更新';
      if (staleBanner) staleBanner.classList.add('show');
    } else if (isOnline) {
      if (meta) { meta.className = 'hmeta online'; }
      if (modeText) modeText.textContent = audioEnabled ? '在线可试听' : '在线只读';
      if (staleBanner) staleBanner.classList.remove('show');
    } else {
      if (meta) { meta.className = 'hmeta'; }
      if (modeText) modeText.textContent = '离线只读';
      if (staleBanner) staleBanner.classList.remove('show');
    }
    if (dlLink) {
      dlLink.style.display = isOnline && !staleServer ? 'inline-flex' : 'none';
      if (isOnline) {
        const dlQs = new URLSearchParams();
        if (DATA.package_id) dlQs.set('package_id', String(DATA.package_id));
        if (localSnapshotSha12) dlQs.set('v', localSnapshotSha12);
        dlLink.href = `/download/transcripts${dlQs.toString() ? `?${dlQs.toString()}` : ''}`;
      }
    }
    // Toggle play buttons in-place without rebuilding paragraph DOM
    const playBtns = document.querySelectorAll('.tr-play-btn');
    for (const btn of playBtns) {
      btn.style.display = audioEnabled && !staleServer ? 'inline-flex' : 'none';
    }
  }

  function renderSpeakerPills() {
    const wrap = $('trSpeakerWrap');
    if (!wrap) return;
    if (SPEAKER_ORDER.length <= 1) {
      wrap.classList.remove('show');
      wrap.innerHTML = '';
      return;
    }
    wrap.classList.add('show');
    const pills = [
      `<button type="button" class="tr-spk-pill${speakerFilter === 'all' ? ' on' : ''}" data-spk="all">全部说话人</button>`,
      ...SPEAKER_ORDER.map(spk => {
        const cls = spkCls(spk);
        const active = speakerFilter === spk ? ' on' : '';
        return `<button type="button" class="tr-spk-pill ${cls}${active}" data-spk="${escHtml(spk)}"><span class="sdot"></span>${escHtml(spk)}</button>`;
      }),
    ];
    wrap.innerHTML = pills.join('');
  }

  function renderSources() {
    const wrap = $('trSources');
    if (!wrap) return;
    const isFiltering = Boolean(searchQuery.trim() || adoptFilter !== 'all' || speakerFilter !== 'all');
    const allFiltered = PARAGRAPHS.filter(p => matchesFilters(p, true));
    const countsBySrc = new Map();
    for (const p of allFiltered) {
      countsBySrc.set(p.source_id, (countsBySrc.get(p.source_id) || 0) + 1);
    }

    const items = [];
    if (SOURCES.length > 1 || isFiltering) {
      items.push(
        `<button type="button" class="tr-src-item${activeSourceId === '__all__' ? ' on' : ''}" data-src="__all__">`
        + `<div class="tr-src-top"><span class="tr-src-name">${isFiltering ? '全部匹配素材' : '全部素材'}</span><span class="tr-src-cnt">${allFiltered.length} 段</span></div>`
        + `<div class="tr-src-sub"><span>共 ${SOURCES.length} 个素材</span></div>`
        + `</button>`
      );
    }

    for (const s of SOURCES) {
      const cnt = countsBySrc.get(s.source_id) || 0;
      const active = activeSourceId === s.source_id ? ' on' : '';
      const subParts = [];
      if (s.duration_sec > 0) subParts.push(fmtShortDur(s.duration_sec));
      subParts.push(`已用 ${Math.round(Number(s.adopted_pct) || 0)}%`);
      const fileHtml = s.original_file && s.original_file !== s.display_name
        ? `<div class="tr-src-file" title="${escHtml(s.original_file)}">${escHtml(s.original_file)}</div>`
        : '';
      items.push(
        `<button type="button" class="tr-src-item${active}" data-src="${escHtml(s.source_id)}">`
        + `<div class="tr-src-top"><span class="tr-src-name" title="${escHtml(s.display_name)}">${escHtml(s.display_name)}</span><span class="tr-src-cnt">${cnt} 段</span></div>`
        + `<div class="tr-src-sub"><span>${subParts.join(' · ')}</span></div>`
        + fileHtml
        + `</button>`
      );
    }
    wrap.innerHTML = items.join('');
  }

  function renderSourceHeader(matchedCount) {
    const hdr = $('trSourceHeader');
    if (!hdr) return;
    if (activeSourceId === '__all__') {
      hdr.innerHTML = `<h1>${searchQuery.trim() ? '跨素材搜索结果' : '全部素材同期声'}</h1>`
        + `<div class="tr-sh-meta"><span>共匹配 ${matchedCount} 段</span><span>${SOURCES.length} 个素材</span></div>`;
      return;
    }
    const src = SOURCES_BY_ID.get(activeSourceId);
    if (!src) {
      hdr.innerHTML = '<h1>全部同期声</h1>';
      return;
    }
    const bits = [];
    if (src.original_file) bits.push(`<code>${escHtml(src.original_file)}</code>`);
    if (src.duration_sec > 0) bits.push(`<span>时长 ${fmtShortDur(src.duration_sec)}</span>`);
    bits.push(`<span>已用 ${src.adopted_count} / 部分 ${src.partial_count} / 未用 ${src.unadopted_count}（${Math.round(Number(src.adopted_pct) || 0)}%）</span>`);
    bits.push(`<span>当前显示 ${matchedCount} 段</span>`);
    hdr.innerHTML = `<h1>${escHtml(src.display_name)}</h1><div class="tr-sh-meta">${bits.join('')}</div>`;
  }

  function adoptionBadgeHtml(p) {
    const st = p.adoption_status || 'unadopted';
    const label = st === 'adopted' ? '已采用' : (st === 'partial' ? '部分采用' : '未采用');
    let chips = '';
    if (Array.isArray(p.used_by) && p.used_by.length) {
      chips = p.used_by.slice(0, 4).map(u => {
        const numLabel = u.no ? `台本 #${u.no}` : u.entryId;
        const tip = u.chapterTitle ? `${u.chapterTitle} · ${numLabel}` : numLabel;
        return `<span class="tr-used-chip" title="${escHtml(tip)}">${escHtml(numLabel)}</span>`;
      }).join('');
      if (p.used_by.length > 4) {
        chips += `<span class="tr-used-chip">+${p.used_by.length - 4}</span>`;
      }
    }
    return `<span class="tr-badge ${escHtml(st)}">${label}</span>${chips}`;
  }

  function renderParagraphList() {
    const listEl = $('trList');
    const loadMoreWrap = $('trLoadMoreWrap');
    const loadMoreBtn = $('trLoadMoreBtn');
    const qStat = $('trQStat');
    const qStatText = $('trQStatText');
    if (!listEl) return;

    const matched = PARAGRAPHS.filter(p => matchesFilters(p, false));
    renderSourceHeader(matched.length);

    const hasFilter = Boolean(searchQuery.trim() || adoptFilter !== 'all' || speakerFilter !== 'all');
    if (qStat && qStatText) {
      qStat.classList.toggle('show', hasFilter);
      qStatText.textContent = `匹配 ${matched.length} 段`;
    }

    if (!matched.length) {
      listEl.innerHTML = `<div class="no-result">当前筛选条件下没有匹配的同期声段落。<button type="button" id="trEmptyReset">重置筛选</button></div>`;
      if (loadMoreWrap) loadMoreWrap.hidden = true;
      const resetBtn = $('trEmptyReset');
      if (resetBtn) resetBtn.addEventListener('click', resetAllFilters);
      hideFloatBar();
      return;
    }

    const slice = matched.slice(0, visibleLimit);
    const playDisplay = audioEnabled && !staleServer ? 'inline-flex' : 'none';
    const htmlParts = slice.map(p => {
      const clsList = ['tr-para'];
      if (targetParagraphId === p.paragraph_id) clsList.push('tr-target');
      if (copiedParagraphIds.has(p.paragraph_id)) clsList.push('tr-copied');
      const isPlayingThis = audioState.playing && audioState.paragraphId === p.paragraph_id;
      const segs = Array.isArray(p.segments) ? p.segments : [];
      const segHtml = segs.map(s => {
        const sCls = ['tr-seg'];
        if (copiedSegmentIds.has(s.segment_id)) sCls.push('tr-seg-copied');
        return `<span class="${sCls.join(' ')}" data-seg-id="${escHtml(s.segment_id)}" data-char-start="${s.char_start}" data-char-end="${s.char_end}">${highlightText(s.text, searchQuery)}</span>`;
      }).join('\n');

      const srcChip = `<span class="tr-psrc" title="${escHtml(p.source_display_name)}">${escHtml(p.source_display_name)}</span>`;
      return (
        `<article class="${clsList.join(' ')}" data-pid="${escHtml(p.paragraph_id)}" data-pidx="${p.index}" data-sid="${escHtml(p.source_id)}">`
        + `<div class="tr-p-head">`
        + `<div class="tr-p-left">`
        + `<span class="tr-pno">${escHtml(p.display_number)}</span>`
        + `<span class="spk ${spkCls(p.speaker)}">${escHtml(p.speaker)}</span>`
        + srcChip
        + `<span class="tr-ptc">${fmtTc(p.start_sec)}–${fmtTc(p.end_sec)}</span>`
        + adoptionBadgeHtml(p)
        + `<span class="tr-copied-tag">已复制</span>`
        + `</div>`
        + `<div class="tr-p-acts">`
        + `<button type="button" class="tr-act tr-play-btn${isPlayingThis ? ' playing' : ''}" data-play-pid="${escHtml(p.paragraph_id)}" style="display:${playDisplay}">${isPlayingThis ? '❚❚ 暂停' : '▶ 试听'}</button>`
        + `<button type="button" class="tr-act tr-copy-btn" data-copy-pid="${escHtml(p.paragraph_id)}">复制整段</button>`
        + `</div>`
        + `</div>`
        + `<div class="tr-p-text">${segHtml}</div>`
        + `</article>`
      );
    });

    listEl.innerHTML = htmlParts.join('');
    if (loadMoreWrap && loadMoreBtn) {
      if (matched.length > slice.length) {
        loadMoreWrap.hidden = false;
        loadMoreBtn.textContent = `加载更多（已显示 ${slice.length} / ${matched.length} 段）`;
      } else {
        loadMoreWrap.hidden = true;
      }
    }
    hideFloatBar();
  }

  function renderAll() {
    renderSpeakerPills();
    renderSources();
    renderParagraphList();
  }

  function resetAllFilters() {
    searchQuery = '';
    adoptFilter = 'all';
    speakerFilter = 'all';
    visibleLimit = PAGE_SIZE;
    if (activeSourceId === '__all__' && (sourceBeforeSearch || SOURCES.length)) {
      activeSourceId = sourceBeforeSearch || SOURCES[0].source_id;
    }
    sourceBeforeSearch = '';
    const qInput = $('trQ');
    if (qInput) qInput.value = '';
    const qClear = $('trQClear');
    if (qClear) qClear.classList.remove('show');
    syncAdoptButtons();
    renderAll();
  }

  function syncAdoptButtons() {
    const seg = $('trAdoptSeg');
    if (!seg) return;
    for (const btn of seg.querySelectorAll('button[data-adopt]')) {
      btn.classList.toggle('on', btn.dataset.adopt === adoptFilter);
    }
  }

  // ---------- Visual copied highlight (in-place, NEVER rebuilds #trList) ----------
  function markCopiedInPlace(paragraphIds, segmentIds) {
    copiedParagraphIds = new Set(paragraphIds || []);
    copiedSegmentIds = new Set(segmentIds || []);
    const listEl = $('trList');
    if (!listEl) return;
    for (const el of listEl.querySelectorAll('.tr-para.tr-copied')) {
      el.classList.remove('tr-copied');
    }
    for (const el of listEl.querySelectorAll('.tr-seg.tr-seg-copied')) {
      el.classList.remove('tr-seg-copied');
    }
    for (const pid of copiedParagraphIds) {
      const pEl = listEl.querySelector(`.tr-para[data-pid="${escCss(pid)}"]`);
      if (pEl) pEl.classList.add('tr-copied');
    }
    for (const sid of copiedSegmentIds) {
      const sEl = listEl.querySelector(`.tr-seg[data-seg-id="${escCss(sid)}"]`);
      if (sEl) sEl.classList.add('tr-seg-copied');
    }
  }

  // ---------- Clipboard writing (HTTPS Clipboard API + HTTP execCommand fallback + manual modal) ----------
  async function copyCitationText(text, meta) {
    let copied = false;
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function' && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        copied = true;
      } catch (_) {
        copied = false;
      }
    }
    if (!copied) {
      // Save current selection range so offscreen textarea copy does NOT erase user's visible highlight!
      const sel = window.getSelection ? window.getSelection() : null;
      const savedRange = sel && sel.rangeCount > 0 ? sel.getRangeAt(0).cloneRange() : null;
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;';
      document.body.appendChild(ta);
      internalCopyInProgress = true;
      try {
        ta.focus({ preventScroll: true });
        ta.select();
        ta.setSelectionRange(0, text.length);
        copied = Boolean(document.execCommand && document.execCommand('copy'));
      } catch (_) {
        copied = false;
      } finally {
        internalCopyInProgress = false;
        document.body.removeChild(ta);
        if (sel && savedRange) {
          try {
            sel.removeAllRanges();
            sel.addRange(savedRange);
          } catch (_) {
            // ignore restore failure
          }
        }
      }
    }
    if (copied) {
      if (meta) markCopiedInPlace(meta.paragraphIds, meta.segmentIds);
      showToast('已复制同期声引用，可切回台本页直接粘贴进批注框');
      return true;
    }
    openManualCopyModal(text);
    return false;
  }

  function openManualCopyModal(text) {
    const modal = $('trManualCopyModal');
    const ta = $('trManualCopyText');
    if (!modal || !ta) return;
    ta.value = text;
    modal.classList.add('show');
    setTimeout(() => {
      ta.focus();
      ta.select();
    }, 20);
  }

  function closeManualCopyModal() {
    const modal = $('trManualCopyModal');
    if (modal) modal.classList.remove('show');
  }

  // ---------- Floating bar (placed BELOW selection by default to avoid Edge Mini Menu) ----------
  function hideFloatBar() {
    const bar = $('trFloatBar');
    if (bar) bar.classList.remove('show');
    activeSelectionResolved = null;
  }

  function positionFloatBar(rect) {
    const bar = $('trFloatBar');
    const playBtn = $('trFbPlay');
    const sep = $('trFbSep');
    if (!bar || !rect) return;
    const canPlay = audioEnabled && !staleServer;
    if (playBtn) playBtn.style.display = canPlay ? 'inline-flex' : 'none';
    if (sep) sep.style.display = canPlay ? 'inline-block' : 'none';

    bar.classList.add('show');
    const bw = bar.offsetWidth || 160;
    const bh = bar.offsetHeight || 30;
    const vw = window.innerWidth || 1200;
    const vh = window.innerHeight || 800;
    let left = rect.left + rect.width / 2 - bw / 2;
    left = Math.max(10, Math.min(vw - bw - 10, left));
    // Prefer BELOW the selection so browser Mini Menu above does not cover our bar
    let top = rect.bottom + 8;
    if (top + bh > vh - 12) {
      top = Math.max(62, rect.top - bh - 8);
    }
    bar.style.left = `${Math.round(left)}px`;
    bar.style.top = `${Math.round(top)}px`;
  }

  function updateSelectionFloatBar() {
    const listEl = $('trList');
    const sel = window.getSelection ? window.getSelection() : null;
    const res = resolveDomSelection(sel, listEl);
    if (!res) {
      hideFloatBar();
      return;
    }
    if (!res.ok) {
      hideFloatBar();
      return;
    }
    activeSelectionResolved = res;
    if (res.rangeRect && (res.rangeRect.width > 0 || res.rangeRect.height > 0)) {
      positionFloatBar(res.rangeRect);
    }
  }

  // ---------- Audio playback ----------
  function stopAudio() {
    if (audioEl) {
      try { audioEl.pause(); } catch (_) {}
      audioEl.src = '';
    }
    if (audioObjectUrl) {
      try { URL.revokeObjectURL(audioObjectUrl); } catch (_) {}
      audioObjectUrl = null;
    }
    audioState.playing = false;
    audioState.activeKey = '';
    audioState.paragraphId = '';
    syncPlayUI();
    const dock = $('trAudioDock');
    if (dock) dock.classList.remove('show');
    if ($('trFloatBar') && $('trFloatBar').classList.contains('show')) {
      updateSelectionFloatBar();
    }
  }

  function syncPlayUI() {
    const player = $('trPlayer');
    if (player) player.classList.toggle('playing', Boolean(audioState.playing));
    for (const btn of document.querySelectorAll('.tr-play-btn')) {
      const on = Boolean(audioState.playing && audioState.paragraphId && btn.dataset.playPid === audioState.paragraphId);
      btn.classList.toggle('playing', on);
      btn.textContent = on ? '❚❚ 暂停' : '▶ 试听';
    }
  }

  function updateAudioProgress() {
    if (!audioEl) return;
    const relStart = Math.max(0, audioState.coreStart - audioState.clipStart);
    const relEnd = Math.max(relStart + 0.05, audioState.effectiveEnd - audioState.clipStart);
    const span = relEnd - relStart;
    const cur = audioEl.currentTime;
    const elapsed = Math.max(0, Math.min(span, cur - relStart));
    const curEl = $('trPlCur');
    const endEl = $('trPlEnd');
    const fillEl = $('trPlFill');
    if (curEl) curEl.textContent = fmtClock(elapsed);
    if (endEl) endEl.textContent = fmtClock(span);
    if (fillEl) fillEl.style.width = `${Math.min(100, Math.max(0, (elapsed / span) * 100)).toFixed(2)}%`;

    if (!audioEl.paused && cur >= relEnd - 0.03) {
      audioEl.pause();
      audioState.playing = false;
      syncPlayUI();
    }
  }

  async function playTranscriptRange(opts) {
    if (!audioEnabled || staleServer) {
      showToast('当前为离线或过期快照，无法在线试听');
      return;
    }
    const key = `${opts.sourceId}|${opts.segFrom}|${opts.segTo}`;
    if (audioEl && audioState.activeKey === key) {
      if (audioState.playing) {
        audioEl.pause();
        audioState.playing = false;
        syncPlayUI();
      } else {
        const relStart = Math.max(0, audioState.coreStart - audioState.clipStart);
        const relEnd = Math.max(relStart + 0.05, audioState.effectiveEnd - audioState.clipStart);
        if (audioEl.currentTime >= relEnd - 0.05 || audioEl.currentTime < relStart - 0.05) {
          audioEl.currentTime = relStart;
        }
        try {
          await audioEl.play();
          audioState.playing = true;
          syncPlayUI();
        } catch (err) {
          showToast(`试听失败：${err && err.message ? err.message : '浏览器阻止了播放'}`);
        }
      }
      return;
    }

    const reqId = ++audioRequestSeq;
    const url = buildTranscriptAudioUrl(opts.sourceId, opts.segFrom, opts.segTo);
    const dock = $('trAudioDock');
    const labelEl = $('trAudioLabel');
    const warnEl = $('trAudioWarn');
    if (labelEl) labelEl.textContent = `加载试听：${opts.label || ''}`;
    if (warnEl) warnEl.hidden = true;
    if (dock) {
      dock.classList.add('show');
      if ($('trFloatBar') && $('trFloatBar').classList.contains('show')) {
        updateSelectionFloatBar();
      }
    }

    try {
      const resp = await fetch(url, { credentials: 'same-origin' });
      if (reqId !== audioRequestSeq) return;
      if (!resp.ok) {
        let msg = `试听请求失败（HTTP ${resp.status}）`;
        try {
          const j = await resp.json();
          if (j && j.error) msg = j.error;
        } catch (_) {}
        showToast(msg, 3500);
        if (resp.status === 409) {
          staleServer = true;
          renderOnlineStatus();
        }
        return;
      }
      const clipStart = Number(resp.headers.get('X-Clip-Start') || 0);
      const clipEnd = Number(resp.headers.get('X-Clip-End') || 0);
      const coreStart = Number(resp.headers.get('X-Core-Start') || opts.startSec || clipStart);
      const coreEnd = Number(resp.headers.get('X-Core-End') || opts.endSec || clipEnd);
      const truncated = resp.headers.get('X-Audio-Truncated') === '1';
      const effectiveEnd = clipEnd > 0 ? Math.min(coreEnd, clipEnd) : coreEnd;
      const blob = await resp.blob();
      if (reqId !== audioRequestSeq) return;

      if (audioObjectUrl) {
        try { URL.revokeObjectURL(audioObjectUrl); } catch (_) {}
      }
      audioObjectUrl = URL.createObjectURL(blob);
      if (!audioEl) {
        audioEl = new Audio();
        audioEl.addEventListener('timeupdate', updateAudioProgress);
        audioEl.addEventListener('ended', () => {
          audioState.playing = false;
          syncPlayUI();
        });
      }
      audioEl.src = audioObjectUrl;
      audioState = {
        activeKey: key,
        sourceId: opts.sourceId,
        segFrom: opts.segFrom,
        segTo: opts.segTo,
        paragraphId: opts.paragraphId || '',
        label: opts.label || '',
        clipStart,
        clipEnd,
        coreStart,
        coreEnd,
        effectiveEnd,
        truncated,
        playing: false,
      };
      if (labelEl) labelEl.textContent = opts.label || '原声试听';
      if (warnEl) {
        if (truncated) {
          const playedSec = Math.max(1, Math.round(effectiveEnd - coreStart));
          warnEl.textContent = `片段较长，仅试听前 ${playedSec} 秒（复制仍含完整定位）`;
          warnEl.hidden = false;
          showToast(`选区较长，当前仅试听前 ${playedSec} 秒`, 3400);
        } else {
          warnEl.hidden = true;
        }
      }

      const relStart = Math.max(0, coreStart - clipStart);
      await new Promise((resolve, reject) => {
        const onLoaded = () => {
          cleanup();
          try { audioEl.currentTime = relStart; } catch (_) {}
          resolve();
        };
        const onErr = () => {
          cleanup();
          reject(new Error('音频解码失败'));
        };
        const cleanup = () => {
          audioEl.removeEventListener('loadedmetadata', onLoaded);
          audioEl.removeEventListener('error', onErr);
        };
        audioEl.addEventListener('loadedmetadata', onLoaded);
        audioEl.addEventListener('error', onErr);
      });
      if (reqId !== audioRequestSeq) return;
      await audioEl.play();
      audioState.playing = true;
      updateAudioProgress();
      syncPlayUI();
    } catch (err) {
      if (reqId !== audioRequestSeq) return;
      showToast(`试听失败：${err && err.message ? err.message : '无法加载音频'}`, 3400);
    }
  }

  // ---------- Deep link handling ----------
  function applyDeepLink(hashStr) {
    const dl = parseDeepLinkHash(hashStr);
    if (!dl) return false;
    let target = null;
    if (dl.pid && PARAGRAPHS_BY_ID.has(dl.pid)) {
      target = PARAGRAPHS_BY_ID.get(dl.pid);
    } else if (dl.src && SOURCES_BY_ID.has(dl.src)) {
      activeSourceId = dl.src;
      const srcParas = PARAGRAPHS.filter(p => p.source_id === dl.src);
      if (dl.t !== null && srcParas.length) {
        // Exact enclosing paragraph first, else nearest by midpoint/boundary distance
        target = srcParas.find(p => dl.t >= p.start_sec - 0.2 && dl.t <= p.end_sec + 0.2) || null;
        if (!target) {
          let bestDist = Infinity;
          for (const p of srcParas) {
            const dist = dl.t < p.start_sec ? (p.start_sec - dl.t) : (dl.t > p.end_sec ? (dl.t - p.end_sec) : 0);
            if (dist < bestDist) {
              bestDist = dist;
              target = p;
            }
          }
        }
      } else if (srcParas.length) {
        target = srcParas[0];
      }
    }
    if (target) {
      activeSourceId = target.source_id;
      adoptFilter = 'all';
      speakerFilter = 'all';
      searchQuery = '';
      targetParagraphId = target.paragraph_id;
      const srcParas = PARAGRAPHS.filter(p => p.source_id === target.source_id);
      const pos = srcParas.findIndex(p => p.paragraph_id === target.paragraph_id);
      if (pos >= visibleLimit) visibleLimit = pos + 50;
      syncAdoptButtons();
      renderAll();
      setTimeout(() => {
        const el = document.querySelector(`.tr-para[data-pid="${escCss(target.paragraph_id)}"]`);
        if (el && typeof el.scrollIntoView === 'function') {
          el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      }, 40);
      return true;
    }
    return false;
  }

  // ---------- Server health & stale-version check ----------
  async function checkServerHealth() {
    if (location.protocol !== 'http:' && location.protocol !== 'https:') {
      isOnline = false;
      audioEnabled = false;
      renderOnlineStatus();
      return;
    }
    try {
      const resp = await fetch('/api/health', { credentials: 'same-origin', cache: 'no-store' });
      if (!resp.ok) {
        isOnline = false;
        audioEnabled = false;
        renderOnlineStatus();
        return;
      }
      const h = await resp.json();
      isOnline = true;
      const pkgMismatch = h.package_id && DATA.package_id && h.package_id !== DATA.package_id;
      const shaMismatch = localSnapshotSha12 && h.transcripts_sha12 && h.transcripts_sha12 !== localSnapshotSha12;
      const disabledNow = h.transcripts_enabled === false;
      serverTranscriptsSha12 = String(h.transcripts_sha12 || localSnapshotSha12 || '');
      staleServer = Boolean(pkgMismatch || shaMismatch || disabledNow);
      const canPlayTranscript = h.transcripts_audio_enabled !== undefined ? h.transcripts_audio_enabled : h.audio_enabled;
      audioEnabled = Boolean(!staleServer && canPlayTranscript && h.transcripts_enabled);
      if (staleServer) {
        const txt = $('trStaleText');
        if (txt) {
          txt.textContent = disabledNow
            ? '当前台本已切换到新版本，且新版本尚未生成「全部同期声」伴生页。'
            : '当前台本已切换到新版本，本页展示的是旧版快照；点击刷新获取最新同期声。';
        }
      }
      renderOnlineStatus();
    } catch (_) {
      isOnline = false;
      audioEnabled = false;
      renderOnlineStatus();
    }
  }

  // ---------- Event wiring ----------
  function bindEvents() {
    const qInput = $('trQ');
    const qClear = $('trQClear');
    const qReset = $('trQReset');
    if (qInput) {
      qInput.addEventListener('compositionstart', () => { searchComposing = true; });
      qInput.addEventListener('compositionend', () => {
        searchComposing = false;
        scheduleSearch(qInput.value);
      });
      qInput.addEventListener('input', () => {
        if (qClear) qClear.classList.toggle('show', Boolean(qInput.value));
        if (!searchComposing) scheduleSearch(qInput.value);
      });
    }
    if (qClear) {
      qClear.addEventListener('click', () => {
        if (qInput) { qInput.value = ''; qInput.focus(); }
        qClear.classList.remove('show');
        searchQuery = '';
        visibleLimit = PAGE_SIZE;
        if (activeSourceId === '__all__' && (sourceBeforeSearch || SOURCES.length)) {
          activeSourceId = sourceBeforeSearch || SOURCES[0].source_id;
        }
        sourceBeforeSearch = '';
        renderAll();
      });
    }
    if (qReset) qReset.addEventListener('click', resetAllFilters);

    const adoptSeg = $('trAdoptSeg');
    if (adoptSeg) {
      adoptSeg.addEventListener('click', ev => {
        const btn = ev.target.closest('button[data-adopt]');
        if (!btn) return;
        adoptFilter = btn.dataset.adopt || 'all';
        visibleLimit = PAGE_SIZE;
        syncAdoptButtons();
        renderAll();
      });
    }

    const spkWrap = $('trSpeakerWrap');
    if (spkWrap) {
      spkWrap.addEventListener('click', ev => {
        const btn = ev.target.closest('button[data-spk]');
        if (!btn) return;
        speakerFilter = btn.dataset.spk || 'all';
        visibleLimit = PAGE_SIZE;
        renderAll();
      });
    }

    const srcWrap = $('trSources');
    if (srcWrap) {
      srcWrap.addEventListener('click', ev => {
        const btn = ev.target.closest('button[data-src]');
        if (!btn) return;
        activeSourceId = btn.dataset.src || '__all__';
        visibleLimit = PAGE_SIZE;
        renderSources();
        renderParagraphList();
        const mainEl = $('trMain');
        if (mainEl) mainEl.scrollTop = 0;
      });
    }

    const loadMoreBtn = $('trLoadMoreBtn');
    if (loadMoreBtn) {
      loadMoreBtn.addEventListener('click', () => {
        visibleLimit += PAGE_SIZE;
        renderParagraphList();
      });
    }

    // Paragraph-level Play / Copy Whole Paragraph buttons
    const listEl = $('trList');
    if (listEl) {
      listEl.addEventListener('click', ev => {
        const copyBtn = ev.target.closest('button[data-copy-pid]');
        if (copyBtn) {
          const p = PARAGRAPHS_BY_ID.get(copyBtn.dataset.copyPid);
          const built = buildFullParagraphSelection(p);
          if (built && built.ok) {
            copyCitationText(built.citation, built);
          }
          return;
        }
        const playBtn = ev.target.closest('button[data-play-pid]');
        if (playBtn) {
          const p = PARAGRAPHS_BY_ID.get(playBtn.dataset.playPid);
          if (!p || !Array.isArray(p.segments) || !p.segments.length) return;
          const firstSeg = p.segments[0];
          const lastSeg = p.segments[p.segments.length - 1];
          playTranscriptRange({
            sourceId: p.source_id,
            segFrom: firstSeg.segment_id,
            segTo: lastSeg.segment_id,
            paragraphId: p.paragraph_id,
            startSec: firstSeg.start_sec,
            endSec: lastSeg.end_sec,
            label: `${p.source_display_name} · ${p.display_number} · ${fmtTc(firstSeg.start_sec)}–${fmtTc(lastSeg.end_sec)}`,
          });
        }
      });
    }

    // Selection tracking (NEVER rebuild #trList on mouseup — preserve browser selection highlight!)
    document.addEventListener('mouseup', () => {
      setTimeout(() => {
        const list = $('trList');
        const sel = window.getSelection ? window.getSelection() : null;
        const res = resolveDomSelection(sel, list);
        if (res && !res.ok && res.error) {
          hideFloatBar();
          showToast(res.error, 3400);
          return;
        }
        updateSelectionFloatBar();
      }, 10);
    });
    document.addEventListener('keyup', ev => {
      if (ev.key === 'Shift' || ev.key.startsWith('Arrow')) {
        updateSelectionFloatBar();
      }
    });
    document.addEventListener('selectionchange', () => {
      const sel = window.getSelection ? window.getSelection() : null;
      if (!sel || sel.isCollapsed) {
        hideFloatBar();
      }
    });

    // Floating bar buttons (mousedown preventDefault preserves visible DOM selection highlight!)
    const fb = $('trFloatBar');
    if (fb) {
      fb.addEventListener('mousedown', ev => { ev.preventDefault(); });
    }
    const fbCopy = $('trFbCopy');
    if (fbCopy) {
      fbCopy.addEventListener('click', () => {
        const res = activeSelectionResolved || resolveDomSelection(window.getSelection(), $('trList'));
        if (!res) return;
        if (!res.ok) {
          showToast(res.error || '无法复制当前选区', 3400);
          return;
        }
        copyCitationText(res.citation, res);
      });
    }
    const fbPlay = $('trFbPlay');
    if (fbPlay) {
      fbPlay.addEventListener('click', () => {
        const res = activeSelectionResolved || resolveDomSelection(window.getSelection(), $('trList'));
        if (!res) return;
        if (!res.ok) {
          showToast(res.error || '无法试听当前选区', 3400);
          return;
        }
        playTranscriptRange({
          sourceId: res.sourceId,
          segFrom: res.segFrom,
          segTo: res.segTo,
          paragraphId: res.paragraphIds.length === 1 ? res.paragraphIds[0] : '',
          startSec: res.startSec,
          endSec: res.endSec,
          label: res.label,
        });
      });
    }

    // Native Cmd/Ctrl+C document-level copy enrichment
    document.addEventListener('copy', ev => {
      if (internalCopyInProgress) return;
      const ae = document.activeElement;
      if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA')) {
        const hasInputSel = typeof ae.selectionStart === 'number'
          && typeof ae.selectionEnd === 'number'
          && ae.selectionStart !== ae.selectionEnd;
        if (hasInputSel) return;
      }
      if (ae && ae.isContentEditable) return;
      const res = resolveDomSelection(window.getSelection(), $('trList'));
      if (!res) return;
      if (!res.ok) {
        ev.preventDefault();
        showToast(res.error || '当前选区不支持合并复制', 3400);
        return;
      }
      if (ev.clipboardData && typeof ev.clipboardData.setData === 'function') {
        ev.preventDefault();
        ev.clipboardData.setData('text/plain', res.citation);
        markCopiedInPlace(res.paragraphIds, res.segmentIds);
        showToast('已复制同期声引用，可切回台本页直接粘贴进批注框');
      }
    });

    const mainEl = $('trMain');
    if (mainEl) {
      mainEl.addEventListener('scroll', hideFloatBar, { passive: true });
    }

    // Audio dock controls
    const plToggle = $('trPlToggle');
    if (plToggle) {
      plToggle.addEventListener('click', () => {
        if (!audioEl || !audioState.activeKey) return;
        playTranscriptRange({
          sourceId: audioState.sourceId,
          segFrom: audioState.segFrom,
          segTo: audioState.segTo,
          paragraphId: audioState.paragraphId,
          startSec: audioState.coreStart,
          endSec: audioState.coreEnd,
          label: audioState.label,
        });
      });
    }
    const plTrack = $('trPlTrack');
    if (plTrack) {
      plTrack.addEventListener('click', ev => {
        if (!audioEl || !audioState.activeKey) return;
        const rect = plTrack.getBoundingClientRect();
        if (!rect.width) return;
        const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
        const relStart = Math.max(0, audioState.coreStart - audioState.clipStart);
        const relEnd = Math.max(relStart + 0.05, audioState.effectiveEnd - audioState.clipStart);
        audioEl.currentTime = relStart + frac * (relEnd - relStart);
        updateAudioProgress();
      });
    }
    const audioClose = $('trAudioClose');
    if (audioClose) audioClose.addEventListener('click', stopAudio);

    // Manual copy modal close
    const modalClose = $('trManualCopyClose');
    if (modalClose) modalClose.addEventListener('click', closeManualCopyModal);
    const modalBg = $('trManualCopyModal');
    if (modalBg) {
      modalBg.addEventListener('click', ev => {
        if (ev.target === modalBg) closeManualCopyModal();
      });
    }

    // Stale banner refresh
    const refreshBtn = $('trRefreshLatest');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => {
        location.href = '/transcripts';
      });
    }

    window.addEventListener('hashchange', () => applyDeepLink(location.hash));
    window.addEventListener('focus', () => { if (isOnline) checkServerHealth(); });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && isOnline) checkServerHealth();
    });
  }

  function scheduleSearch(val) {
    if (searchTimer) clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      const next = String(val || '');
      if (next === searchQuery) return;
      searchQuery = next;
      visibleLimit = PAGE_SIZE;
      // When typing a query, default to searching across all sources if >1 source
      if (searchQuery.trim() && SOURCES.length > 1) {
        if (activeSourceId !== '__all__') sourceBeforeSearch = activeSourceId;
        activeSourceId = '__all__';
      } else if (!searchQuery.trim() && activeSourceId === '__all__' && (sourceBeforeSearch || SOURCES.length)) {
        activeSourceId = sourceBeforeSearch || SOURCES[0].source_id;
        sourceBeforeSearch = '';
      }
      renderAll();
    }, 120);
  }

  function init() {
    const metaTag = document.querySelector('meta[name="roughcut-snapshot-sha"]');
    localSnapshotSha12 = metaTag ? String(metaTag.getAttribute('content') || '').trim() : '';
    renderHeader();
    bindEvents();
    if (!applyDeepLink(location.hash)) {
      renderAll();
    }
    checkServerHealth();
  }

  // Expose testable helpers on globalThis for Node VM unit verification (read-only)
  if (typeof window !== 'undefined') {
    window.__ROUGHCUT_TRANSCRIPTS_TEST__ = {
      utf16ToCodePoints,
      codePointSlice,
      findCodePointOccurrences,
      trimCodePointSpan,
      parseDeepLinkHash,
      checkSelectionAdjacency,
      formatTranscriptCitation,
      buildFullParagraphSelection,
      buildTranscriptAudioUrl,
      resolveDomSelection,
    };
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
