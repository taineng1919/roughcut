/* ============================================================================
 * Roughcut / 台本（script-roughcut）交互审阅页逻辑引擎
 *
 * - 零外部依赖，离线 file:// 双击即用；接入 serve_review.py 后自动直连实时存档
 * - 首页检测到 ?token= 立即通过 history.replaceState 清除地址栏令牌
 * - 服务端单调 state_revision + per-entry baseRev 无时钟并发合并
 * - 零草稿态原地实时保存 + 历史旧版 drafts 三路径安全显式转存
 * - 跨段范围批注全链路保留 + 真实 /api/audio 只读原声试听与规范化双端 DOM 划词定位
 * ============================================================================ */

(() => {
  'use strict';

  // Strip ?token= from URL bar immediately on first LAN entry (cookie already set by server)
  try {
    if (typeof location !== 'undefined' && location.search && /[?&]token=/.test(location.search)) {
      const u = new URL(location.href);
      u.searchParams.delete('token');
      const cleaned = u.pathname + (u.searchParams.toString() ? '?' + u.searchParams.toString() : '') + u.hash;
      if (typeof history !== 'undefined' && typeof history.replaceState === 'function') {
        history.replaceState(null, '', cleaned);
      }
    }
  } catch (_) {}

  // Pure revision-first snapshot ordering controller (exported for automated tests)
  function createSyncOrderTracker() {
    let lastSyncedRevision = -1;
    let lastAppliedSeqAtRevision = 0;
    return {
      shouldApplySnapshot(respRevision, reqSeq) {
        const rev = Number.isInteger(respRevision) ? respRevision : 0;
        const seq = Number.isInteger(reqSeq) ? reqSeq : 0;
        if (rev > lastSyncedRevision) {
          lastSyncedRevision = rev;
          lastAppliedSeqAtRevision = seq;
          return true;
        }
        if (rev < lastSyncedRevision) {
          return false;
        }
        if (seq >= lastAppliedSeqAtRevision) {
          lastAppliedSeqAtRevision = seq;
          return true;
        }
        return false;
      },
      getState() {
        return { lastSyncedRevision, lastAppliedSeqAtRevision };
      },
    };
  }

  function getSafeLocalStorage() {
    try {
      if (typeof localStorage !== 'undefined' && localStorage) return localStorage;
    } catch (_) {}
    return null;
  }

  function makeConflictKey(cf) {
    if (!cf || typeof cf !== 'object') return '';
    if (cf.kind === 'comment') {
      const lc = cf.localComment && typeof cf.localComment === 'object'
        ? [
            String(cf.localComment.entryId || ''),
            String(cf.localComment.endEntryId || cf.localComment.entryId || ''),
            Array.isArray(cf.localComment.entryIds) ? cf.localComment.entryIds.map(String) : [],
            String(cf.localComment.rangeLabel || ''),
            String(cf.localComment.status || ''),
            String(cf.localComment.text || ''),
            String(cf.localComment.quote || ''),
          ]
        : null;
      return `comment:${String(cf.commentId || '')}|${JSON.stringify(lc)}`;
    }
    const ld = cf.localDraft && typeof cf.localDraft === 'object'
      ? [String(cf.localDraft.status || ''), String(cf.localDraft.text || ''), String(cf.localDraft.quote || '')]
      : null;
    return `draft:${String(cf.entryId || '')}|${String(cf.action || 'upsert')}|${JSON.stringify(ld)}`;
  }

  // Keep recorded conflict server_rev / server_value synchronized with newer authoritative snapshots
  function refreshConflictsWithRemote(unresolvedConflicts, remoteState) {
    if (!Array.isArray(unresolvedConflicts) || !unresolvedConflicts.length || !remoteState) {
      return unresolvedConflicts;
    }
    const remoteCommentsById = new Map(
      (Array.isArray(remoteState.comments) ? remoteState.comments : [])
        .filter(c => c && c.id)
        .map(c => [c.id, c])
    );
    const remoteDelSet = new Set(Array.isArray(remoteState.deletedIds) ? remoteState.deletedIds : []);
    const remoteDrafts = remoteState.drafts || {};
    const remoteCleared = remoteState.draftClearedRev || {};

    const nextList = [];
    for (const cf of unresolvedConflicts) {
      if (!cf || typeof cf !== 'object') continue;
      if (cf.kind === 'comment') {
        if (remoteDelSet.has(cf.commentId)) continue;
        const srv = remoteCommentsById.get(cf.commentId);
        if (srv) {
          const srvRev = Number.isInteger(srv.rev) ? srv.rev : 0;
          if (srvRev >= (Number.isInteger(cf.server_rev) ? cf.server_rev : 0)) {
            nextList.push({ ...cf, server_rev: srvRev, server_value: { ...srv } });
            continue;
          }
        }
        nextList.push(cf);
      } else {
        const dObj = remoteDrafts[cf.entryId];
        const dRev = dObj && Number.isInteger(dObj.rev) ? dObj.rev : 0;
        const cRev = Number.isInteger(remoteCleared[cf.entryId]) ? remoteCleared[cf.entryId] : 0;
        const srvRev = Math.max(dRev, cRev);
        if (srvRev >= (Number.isInteger(cf.server_rev) ? cf.server_rev : 0)) {
          nextList.push({
            ...cf,
            server_rev: srvRev,
            server_value: dObj ? { ...dObj } : null,
          });
        } else {
          nextList.push(cf);
        }
      }
    }
    unresolvedConflicts.splice(0, unresolvedConflicts.length, ...nextList);
    return unresolvedConflicts;
  }

  // Pure batch-acknowledgement & conflict reconciliation helper (exported for automated tests)
  function reconcileBatchAck(params) {
    const {
      batch,
      conflicts = [],
      remoteState = null,
      currentAuthoritativeState = null,
      dirtyCommentUpserts,
      dirtyCommentDeletes,
      dirtyDraftUpserts,
      dirtyDraftClears,
      dirtyDraftConverts = null,
      unresolvedConflicts,
    } = params;

    const conflictByCommentId = new Map();
    const conflictByDraftEntry = new Map();
    for (const cf of (conflicts || [])) {
      if (!cf || typeof cf !== 'object') continue;
      if (cf.kind === 'comment' && cf.commentId) conflictByCommentId.set(cf.commentId, cf);
      if (cf.kind === 'draft' && cf.entryId) conflictByDraftEntry.set(cf.entryId, cf);
    }

    const knownDeleted = new Set();
    for (const cid of (remoteState && Array.isArray(remoteState.deletedIds) ? remoteState.deletedIds : [])) {
      knownDeleted.add(cid);
    }
    for (const cid of (currentAuthoritativeState && Array.isArray(currentAuthoritativeState.deletedIds) ? currentAuthoritativeState.deletedIds : [])) {
      knownDeleted.add(cid);
    }
    for (const cid of dirtyCommentDeletes) knownDeleted.add(cid);

    const remoteCommentsById = new Map();
    for (const c of (remoteState && Array.isArray(remoteState.comments) ? remoteState.comments : [])) {
      if (c && c.id) remoteCommentsById.set(c.id, c);
    }
    const remoteDrafts = (remoteState && remoteState.drafts) || {};
    const remoteCleared = (remoteState && remoteState.draftClearedRev) || {};
    const remoteDraftRev = ek => {
      const dRev = remoteDrafts[ek] && Number.isInteger(remoteDrafts[ek].rev) ? remoteDrafts[ek].rev : 0;
      const cRev = Number.isInteger(remoteCleared[ek]) ? remoteCleared[ek] : 0;
      return Math.max(dRev, cRev);
    };

    const upsertConflict = item => {
      const normalized = { ...item, key: makeConflictKey(item) };
      const idx = unresolvedConflicts.findIndex(x => x.key === normalized.key);
      if (idx >= 0) unresolvedConflicts[idx] = normalized;
      else unresolvedConflicts.push(normalized);
    };
    const removeCommentConflicts = cid => {
      for (let i = unresolvedConflicts.length - 1; i >= 0; i -= 1) {
        if (unresolvedConflicts[i] && unresolvedConflicts[i].kind === 'comment' && unresolvedConflicts[i].commentId === cid) {
          unresolvedConflicts.splice(i, 1);
        }
      }
    };

    let recordedAnyConflict = false;

    // 1. Deleted comment tombstones
    for (const cid of batch.meta.deletedIds) {
      dirtyCommentDeletes.delete(cid);
      removeCommentConflicts(cid);
    }

    // 2. Comment upserts
    for (const [cid, gen] of batch.meta.commentUpsertGens.entries()) {
      const cur = dirtyCommentUpserts.get(cid);
      const cf = conflictByCommentId.get(cid);
      if (cf) {
        dirtyCommentUpserts.delete(cid);
        if (knownDeleted.has(cid)) {
          removeCommentConflicts(cid);
          continue;
        }
        const submitted = batch.upsertComments.find(x => x.id === cid);
        const localComment = cur ? { ...cur.op } : (submitted ? { ...submitted } : null);
        upsertConflict({
          kind: 'comment',
          commentId: cid,
          entryId: (localComment && localComment.entryId) || (cf.server_value && cf.server_value.entryId) || '',
          server_rev: Number.isInteger(cf.server_rev) ? cf.server_rev : 0,
          server_value: cf.server_value || null,
          localComment,
        });
        recordedAnyConflict = true;
      } else {
        const srv = remoteCommentsById.get(cid);
        const srvRev = srv && Number.isInteger(srv.rev) ? srv.rev : 0;
        if (cur && cur.editGen === gen) {
          dirtyCommentUpserts.delete(cid);
        } else if (cur && cur.editGen > gen) {
          cur.baseRev = Math.max(Number.isInteger(cur.baseRev) ? cur.baseRev : 0, srvRev);
        }
      }
    }

    // 2b. Atomic legacy draft conversions
    if (dirtyDraftConverts && batch.meta.draftConvertGens) {
      for (const [ek, gen] of batch.meta.draftConvertGens.entries()) {
        const curConv = dirtyDraftConverts.get(ek);
        const cf = conflictByDraftEntry.get(ek);
        if (cf) {
          const submitted = (batch.convertDrafts || []).find(x => x.entryId === ek);
          dirtyDraftConverts.delete(ek);
          upsertConflict({
            kind: 'draft',
            action: 'convert',
            entryId: ek,
            server_rev: Number.isInteger(cf.server_rev) ? cf.server_rev : 0,
            server_value: cf.server_value || null,
            localDraft: submitted
              ? { text: submitted.text, status: submitted.status || '', quote: submitted.quote || '' }
              : null,
          });
          recordedAnyConflict = true;
        } else if (curConv && curConv.editGen === gen) {
          dirtyDraftConverts.delete(ek);
        }
      }
    }

    // 3. Draft upserts
    for (const [ek, gen] of batch.meta.draftUpsertGens.entries()) {
      const curUpsert = dirtyDraftUpserts.get(ek);
      const curClear = dirtyDraftClears.get(ek);
      const cf = conflictByDraftEntry.get(ek);
      if (cf) {
        const submitted = batch.upsertDrafts.find(x => x.entryId === ek);
        const latestIsClear = !curUpsert && !!curClear;
        const effectiveAction = latestIsClear ? 'clear' : (cf.action || 'upsert');
        const localDraft = curUpsert
          ? { text: curUpsert.text, status: curUpsert.status, quote: curUpsert.quote }
          : (latestIsClear ? null : (submitted ? { text: submitted.text, status: submitted.status, quote: submitted.quote } : null));
        dirtyDraftUpserts.delete(ek);
        dirtyDraftClears.delete(ek);
        upsertConflict({
          kind: 'draft',
          action: effectiveAction,
          entryId: ek,
          server_rev: Number.isInteger(cf.server_rev) ? cf.server_rev : 0,
          server_value: cf.server_value || null,
          localDraft,
        });
        recordedAnyConflict = true;
      } else {
        const srvRev = remoteDraftRev(ek);
        if (curUpsert && curUpsert.editGen === gen) {
          dirtyDraftUpserts.delete(ek);
        } else if (curUpsert && curUpsert.editGen > gen) {
          curUpsert.baseRev = Math.max(Number.isInteger(curUpsert.baseRev) ? curUpsert.baseRev : 0, srvRev);
        }
        if (curClear && curClear.editGen > gen) {
          curClear.baseRev = Math.max(Number.isInteger(curClear.baseRev) ? curClear.baseRev : 0, srvRev);
        }
      }
    }

    // 4. Draft clears
    for (const [ek, gen] of batch.meta.draftClearGens.entries()) {
      const curClear = dirtyDraftClears.get(ek);
      const curUpsert = dirtyDraftUpserts.get(ek);
      const cf = conflictByDraftEntry.get(ek);
      if (cf) {
        const latestIsUpsert = !!curUpsert;
        const effectiveAction = latestIsUpsert ? 'upsert' : 'clear';
        const localDraft = curUpsert
          ? { text: curUpsert.text, status: curUpsert.status, quote: curUpsert.quote }
          : null;
        dirtyDraftClears.delete(ek);
        dirtyDraftUpserts.delete(ek);
        upsertConflict({
          kind: 'draft',
          action: effectiveAction,
          entryId: ek,
          server_rev: Number.isInteger(cf.server_rev) ? cf.server_rev : 0,
          server_value: cf.server_value || null,
          localDraft,
        });
        recordedAnyConflict = true;
      } else {
        const srvRev = remoteDraftRev(ek);
        if (curClear && curClear.editGen === gen) {
          dirtyDraftClears.delete(ek);
        } else if (curClear && curClear.editGen > gen) {
          curClear.baseRev = Math.max(Number.isInteger(curClear.baseRev) ? curClear.baseRev : 0, srvRev);
        }
        if (curUpsert && curUpsert.editGen > gen) {
          curUpsert.baseRev = Math.max(Number.isInteger(curUpsert.baseRev) ? curUpsert.baseRev : 0, srvRev);
        }
      }
    }

    if (currentAuthoritativeState) {
      refreshConflictsWithRemote(unresolvedConflicts, currentAuthoritativeState);
    }

    return recordedAnyConflict;
  }

  // Per-instance localStorage recovery buckets (zero shared-key RMW race)
  function createTabRecoveryManager() {
    const listPrefixedKeys = (store, prefix) => {
      const keys = [];
      if (!store) return keys;
      try {
        const len = Number(store.length) || 0;
        for (let i = 0; i < len; i += 1) {
          const k = typeof store.key === 'function' ? store.key(i) : null;
          if (typeof k === 'string' && k.startsWith(prefix)) keys.push(k);
        }
      } catch (_) {}
      return keys;
    };
    const readRawAndParsed = (store, fullKey) => {
      let raw = null;
      try {
        raw = store ? store.getItem(fullKey) : null;
      } catch (_) {
        return { raw: null, bucket: null };
      }
      try {
        const parsed = JSON.parse(raw || 'null');
        return {
          raw,
          bucket: parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null,
        };
      } catch (_) {
        return { raw, bucket: null };
      }
    };
    const readOne = (store, fullKey) => readRawAndParsed(store, fullKey).bucket;
    return {
      createInstanceId() {
        try {
          if (typeof crypto !== 'undefined' && crypto && typeof crypto.randomUUID === 'function') {
            return 'inst-' + crypto.randomUUID();
          }
        } catch (_) {}
        return 'inst-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10);
      },
      writeBucket(store, bucketPrefix, instanceId, payload, nowMs = Date.now()) {
        if (!store || !bucketPrefix || !instanceId) return false;
        const fullKey = bucketPrefix + instanceId;
        const hasConflicts = Array.isArray(payload.conflicts) && payload.conflicts.length > 0;
        const hasPending = !!payload.hasPending;
        try {
          if (hasConflicts || hasPending) {
            store.setItem(fullKey, JSON.stringify({
              updatedAt: nowMs,
              closed: false,
              conflicts: hasConflicts ? payload.conflicts : [],
              pending: hasPending ? payload.pending : null,
            }));
          } else {
            store.removeItem(fullKey);
          }
          return true;
        } catch (_) {
          return false;
        }
      },
      markClosed(store, bucketPrefix, instanceId, nowMs = Date.now()) {
        if (!store || !bucketPrefix || !instanceId) return;
        const fullKey = bucketPrefix + instanceId;
        const existing = readOne(store, fullKey);
        if (!existing) return;
        try {
          store.setItem(fullKey, JSON.stringify({ ...existing, closed: true, updatedAt: nowMs }));
        } catch (_) {}
      },
      loadAndAdopt(store, bucketPrefix, instanceId, nowMs = Date.now(), staleMs = 15000) {
        const result = {
          conflicts: [],
          pending: { commentUpserts: [], commentDeletes: [], draftUpserts: [], draftClears: [] },
        };
        if (!store || !bucketPrefix || !instanceId) return result;
        const ownKey = bucketPrefix + instanceId;
        const allKeys = listPrefixedKeys(store, bucketPrefix).sort();

        const conflictByKey = new Map();
        const addConflictDistinct = cf => {
          if (!cf || typeof cf !== 'object' || (cf.kind !== 'comment' && cf.kind !== 'draft')) return;
          const normKey = makeConflictKey(cf);
          if (!normKey) return;
          conflictByKey.set(normKey, { ...cf, key: normKey });
        };

        const commentUpsertById = new Map();
        const commentDeleteSet = new Set();
        const draftUpsertByEntry = new Map();
        const draftClearByEntry = new Map();
        const adoptedKeys = [];
        const rawSnapshotByKey = new Map();

        for (const fullKey of allKeys) {
          const { raw: rawVal, bucket } = readRawAndParsed(store, fullKey);
          if (!bucket) {
            if (fullKey !== ownKey) {
              adoptedKeys.push(fullKey);
              rawSnapshotByKey.set(fullKey, rawVal);
            }
            continue;
          }
          const isOwn = fullKey === ownKey;
          const isClosed = bucket.closed === true;
          const isStale = (nowMs - (Number(bucket.updatedAt) || 0)) >= staleMs;
          if (!isOwn && !isClosed && !isStale) {
            continue;
          }
          adoptedKeys.push(fullKey);
          rawSnapshotByKey.set(fullKey, rawVal);

          for (const cf of (Array.isArray(bucket.conflicts) ? bucket.conflicts : [])) {
            addConflictDistinct(cf);
          }
          const pend = bucket.pending;
          if (pend && typeof pend === 'object') {
            for (const item of (Array.isArray(pend.commentUpserts) ? pend.commentUpserts : [])) {
              if (!item || !item.id || !item.op) continue;
              const prev = commentUpsertById.get(item.id);
              const prevIds = prev && Array.isArray(prev.op.entryIds) ? JSON.stringify(prev.op.entryIds) : '';
              const nextIds = Array.isArray(item.op.entryIds) ? JSON.stringify(item.op.entryIds) : '';
              if (
                prev
                && (
                  prev.op.text !== item.op.text
                  || prev.op.status !== item.op.status
                  || prev.op.quote !== item.op.quote
                  || String(prev.op.entryId || '') !== String(item.op.entryId || '')
                  || String(prev.op.endEntryId || prev.op.entryId || '') !== String(item.op.endEntryId || item.op.entryId || '')
                  || prevIds !== nextIds
                  || String(prev.op.rangeLabel || '') !== String(item.op.rangeLabel || '')
                )
              ) {
                addConflictDistinct({
                  kind: 'comment',
                  commentId: item.id,
                  entryId: item.op.entryId || prev.op.entryId || '',
                  server_rev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
                  server_value: null,
                  localComment: { ...item.op },
                });
              } else {
                commentUpsertById.set(item.id, item);
              }
            }
            for (const cid of (Array.isArray(pend.commentDeletes) ? pend.commentDeletes : [])) {
              if (typeof cid === 'string' && cid) commentDeleteSet.add(cid);
            }
            for (const item of (Array.isArray(pend.draftUpserts) ? pend.draftUpserts : [])) {
              if (!item || !item.entryId) continue;
              if (draftClearByEntry.has(item.entryId)) {
                const prevClear = draftClearByEntry.get(item.entryId);
                draftClearByEntry.delete(item.entryId);
                addConflictDistinct({
                  kind: 'draft',
                  action: 'clear',
                  entryId: item.entryId,
                  server_rev: Number.isInteger(prevClear && prevClear.baseRev) ? prevClear.baseRev : 0,
                  server_value: null,
                  localDraft: null,
                });
              }
              const prev = draftUpsertByEntry.get(item.entryId);
              if (
                prev
                && (
                  prev.text !== item.text
                  || prev.status !== item.status
                  || prev.quote !== item.quote
                )
              ) {
                addConflictDistinct({
                  kind: 'draft',
                  action: 'upsert',
                  entryId: item.entryId,
                  server_rev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
                  server_value: null,
                  localDraft: { text: item.text, status: item.status, quote: item.quote },
                });
              } else {
                draftUpsertByEntry.set(item.entryId, item);
              }
            }
            for (const item of (Array.isArray(pend.draftClears) ? pend.draftClears : [])) {
              if (!item || !item.entryId) continue;
              if (draftUpsertByEntry.has(item.entryId)) {
                addConflictDistinct({
                  kind: 'draft',
                  action: 'clear',
                  entryId: item.entryId,
                  server_rev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
                  server_value: null,
                  localDraft: null,
                });
              } else {
                draftClearByEntry.set(item.entryId, item);
              }
            }
          }
        }

        result.conflicts = [...conflictByKey.values()];
        result.pending = {
          commentUpserts: [...commentUpsertById.values()],
          commentDeletes: [...commentDeleteSet],
          draftUpserts: [...draftUpsertByEntry.values()],
          draftClears: [...draftClearByEntry.values()],
        };
        const hasPending = (
          result.pending.commentUpserts.length > 0
          || result.pending.commentDeletes.length > 0
          || result.pending.draftUpserts.length > 0
          || result.pending.draftClears.length > 0
        );

        let persistedOk = true;
        if (result.conflicts.length > 0 || hasPending) {
          persistedOk = this.writeBucket(
            store,
            bucketPrefix,
            instanceId,
            { conflicts: result.conflicts, hasPending, pending: hasPending ? result.pending : null },
            nowMs
          );
        }
        if (persistedOk) {
          for (const oldKey of adoptedKeys) {
            if (oldKey !== ownKey) {
              try {
                if (store.getItem(oldKey) === rawSnapshotByKey.get(oldKey)) {
                  store.removeItem(oldKey);
                }
              } catch (_) {}
            }
          }
        }
        return result;
      },
    };
  }

  // Normalized document-ordered DOM body-text intersection resolution (Text-node & spillover safe)
  function resolveSelectionAudioRange(sel, entriesById) {
    if (!sel || typeof sel.rangeCount !== 'number' || sel.rangeCount < 1) return null;
    const rawText = String(sel).trim();
    if (!rawText) return null;
    const range = typeof sel.getRangeAt === 'function' ? sel.getRangeAt(0) : null;
    if (!range || range.collapsed) return null;
    const toEl = node => (node ? (node.nodeType === 1 ? node : node.parentElement) : null);
    const startEl = toEl(range.startContainer);
    const endEl = toEl(range.endContainer);
    if (!startEl || !endEl) return null;

    // Unified real-DOM path: intersect range strictly with non-empty body text nodes inside #script
    const scriptEl = typeof document !== 'undefined' && typeof document.getElementById === 'function'
      ? document.getElementById('script')
      : null;
    const hasRealDomRange = Boolean(
      scriptEl
      && typeof document.createTreeWalker === 'function'
      && typeof document.createRange === 'function'
      && typeof Range !== 'undefined'
      && typeof range.compareBoundaryPoints === 'function'
      && typeof NodeFilter !== 'undefined'
      && typeof scriptEl.querySelectorAll === 'function'
    );
    if (hasRealDomRange) {
      const mainEl = typeof document.getElementById === 'function' ? document.getElementById('main') : null;
      const inChrome = el => Boolean(
        el
        && typeof el.closest === 'function'
        && el.closest('header, nav, aside, .float-bar, .toast, .iframe-banner')
      );
      if (mainEl && typeof mainEl.contains === 'function') {
        const startInMain = mainEl.contains(startEl);
        const endInMain = mainEl.contains(endEl);
        // Ignore whole-page Ctrl/Cmd+A or selections starting/ending purely outside #main
        if (!startInMain && !endInMain) return null;
        if (!startInMain && inChrome(startEl)) return null;
      }

      const hitCardIds = [];
      const hitCardSet = new Set();
      let firstHitCardEl = null;
      const segIndicesByCard = new Map();
      const blockChunks = [];
      let currentBlock = null;
      let currentChunk = '';
      const clipped = document.createRange();
      const walker = document.createTreeWalker(scriptEl, NodeFilter.SHOW_TEXT);
      let tn = walker.nextNode();
      while (tn) {
        const val = tn.nodeValue || '';
        if (val.length > 0) {
          const parentEl = tn.parentElement;
          const bodyEl = parentEl && typeof parentEl.closest === 'function'
            ? parentEl.closest('.turn-txt, .p-text')
            : null;
          const cardEl = bodyEl && typeof bodyEl.closest === 'function'
            ? bodyEl.closest('.entry-card[data-id]')
            : null;
          const cardId = cardEl && cardEl.dataset ? cardEl.dataset.id : '';
          if (bodyEl && cardId) {
            let cmpStartToEnd = 1;
            let cmpEndToStart = -1;
            let cmpStartToStart = 0;
            let cmpEndToEnd = 0;
            let cmpOk = true;
            try {
              clipped.selectNodeContents(tn);
              // DOM spec: START_TO_END compares range.end vs clipped.start (<= 0 => range ends at/before tn start)
              cmpStartToEnd = range.compareBoundaryPoints(Range.START_TO_END, clipped);
              if (cmpStartToEnd <= 0) break;
              // DOM spec: END_TO_START compares range.start vs clipped.end (>= 0 => range starts at/after tn end)
              cmpEndToStart = range.compareBoundaryPoints(Range.END_TO_START, clipped);
              if (cmpEndToStart >= 0) {
                tn = walker.nextNode();
                continue;
              }
              cmpStartToStart = range.compareBoundaryPoints(Range.START_TO_START, clipped);
              cmpEndToEnd = range.compareBoundaryPoints(Range.END_TO_END, clipped);
            } catch (_) {
              cmpOk = false;
            }
            if (cmpOk) {
              try {
                if (cmpStartToStart > 0) clipped.setStart(range.startContainer, range.startOffset);
                if (cmpEndToEnd < 0) clipped.setEnd(range.endContainer, range.endOffset);
                const piece = clipped.toString();
                if (piece.length > 0) {
                  if (bodyEl !== currentBlock) {
                    if (currentChunk) blockChunks.push(currentChunk);
                    currentBlock = bodyEl;
                    currentChunk = piece;
                  } else {
                    currentChunk += piece;
                  }
                  if (!hitCardSet.has(cardId)) {
                    hitCardSet.add(cardId);
                    hitCardIds.push(cardId);
                    if (!firstHitCardEl) firstHitCardEl = cardEl;
                  }
                  const segEl = parentEl.closest('[data-seg-idx]');
                  if (segEl && segEl.dataset && segEl.dataset.segIdx != null && segEl.dataset.segIdx !== '') {
                    const segNum = Number(segEl.dataset.segIdx);
                    if (!segIndicesByCard.has(cardId)) segIndicesByCard.set(cardId, []);
                    segIndicesByCard.get(cardId).push(segNum);
                  }
                }
              } catch (_) {}
            }
          }
        }
        tn = walker.nextNode();
      }
      if (currentChunk) blockChunks.push(currentChunk);
      const cleanText = blockChunks.join('\n').trim();
      if (!hitCardIds.length || !cleanText) return null;
      if (hitCardIds.length > 1) {
        return {
          sameCard: false,
          entryId: hitCardIds[0],
          endEntryId: hitCardIds[hitCardIds.length - 1],
          text: cleanText,
          audioRange: null,
        };
      }
      const entryId = hitCardIds[0];
      let quoteRange = null;
      if (firstHitCardEl && typeof firstHitCardEl.querySelectorAll === 'function') {
        try {
          const bodyEls = Array.from(firstHitCardEl.querySelectorAll('.turn-txt, .p-text'));
          if (bodyEls.length) {
            const fullParts = [];
            let cpCursor = 0;
            let minHitCp = null;
            let maxHitCp = null;
            const qrClip = document.createRange();
            for (let bi = 0; bi < bodyEls.length; bi += 1) {
              if (bi > 0) {
                fullParts.push('\n');
                cpCursor += 1;
              }
              const bEl = bodyEls[bi];
              const bWalker = document.createTreeWalker(bEl, NodeFilter.SHOW_TEXT);
              let btn = bWalker.nextNode();
              while (btn) {
                const bVal = btn.nodeValue || '';
                const bCpLen = Array.from(bVal).length;
                fullParts.push(bVal);
                if (bVal.length > 0) {
                  try {
                    qrClip.selectNodeContents(btn);
                    const cSE = range.compareBoundaryPoints(Range.START_TO_END, qrClip);
                    const cES = range.compareBoundaryPoints(Range.END_TO_START, qrClip);
                    if (cSE > 0 && cES < 0) {
                      const cSS = range.compareBoundaryPoints(Range.START_TO_START, qrClip);
                      const cEE = range.compareBoundaryPoints(Range.END_TO_END, qrClip);
                      const ls = cSS > 0 && range.startContainer === btn ? range.startOffset : 0;
                      const le = cEE < 0 && range.endContainer === btn ? range.endOffset : bVal.length;
                      const hs = cpCursor + Array.from(bVal.slice(0, ls)).length;
                      const he = cpCursor + Array.from(bVal.slice(0, le)).length;
                      if (he > hs) {
                        if (minHitCp === null || hs < minHitCp) minHitCp = hs;
                        if (maxHitCp === null || he > maxHitCp) maxHitCp = he;
                      }
                    }
                  } catch (_) {}
                }
                cpCursor += bCpLen;
                btn = bWalker.nextNode();
              }
            }
            if (minHitCp !== null && maxHitCp !== null && maxHitCp > minHitCp) {
              const fullBody = fullParts.join('');
              const fullCps = Array.from(fullBody);
              const rawSelStr = fullCps.slice(minHitCp, maxHitCp).join('');
              const lm = rawSelStr.match(/^\s+/);
              const tm = rawSelStr.match(/\s+$/);
              const stCp = minHitCp + (lm ? Array.from(lm[0]).length : 0);
              const enCp = maxHitCp - (tm ? Array.from(tm[0]).length : 0);
              if (enCp > stCp) {
                const qCps = fullCps.slice(stCp, enCp);
                const qStr = qCps.join('');
                if (qStr === cleanText) {
                  let occ = 0;
                  const qLen = qCps.length;
                  for (let i = 0; i <= fullCps.length - qLen; i += 1) {
                    if (i === stCp) break;
                    let eq = true;
                    for (let j = 0; j < qLen; j += 1) {
                      if (fullCps[i + j] !== qCps[j]) { eq = false; break; }
                    }
                    if (eq) occ += 1;
                  }
                  quoteRange = { start: stCp, end: enCp, occurrence: occ };
                }
              }
            }
          }
        } catch (_) {}
      }
      const entry = entriesById ? entriesById[entryId] : null;
      const segs = entry && Array.isArray(entry.audioSegments) ? entry.audioSegments : [];
      if (!segs.length || (entry && entry.nonContiguousAudio)) {
        return { sameCard: true, entryId, text: cleanText, quoteRange, audioRange: null };
      }
      const rawIndices = segIndicesByCard.get(entryId) || [];
      const validIdx = rawIndices.filter(i => Number.isInteger(i) && i >= 0 && i < segs.length);
      if (!validIdx.length) {
        return { sameCard: true, entryId, text: cleanText, quoteRange, audioRange: null };
      }
      const minIdx = Math.min(...validIdx);
      const maxIdx = Math.max(...validIdx);
      const segSec = seg => {
        if (!seg || typeof seg !== 'object') return null;
        const st = seg.start_ticks != null ? seg.start_ticks : seg.startTicks;
        const et = seg.end_ticks != null ? seg.end_ticks : seg.endTicks;
        if (typeof st === 'number' && typeof et === 'number' && Number.isFinite(st) && Number.isFinite(et) && st >= 0 && et >= st) {
          return [Math.round((st / 120000) * 1000) / 1000, Math.round((et / 120000) * 1000) / 1000];
        }
        if (typeof seg.startSeconds === 'number' && typeof seg.endSeconds === 'number' && Number.isFinite(seg.startSeconds) && Number.isFinite(seg.endSeconds)) {
          return [seg.startSeconds, seg.endSeconds];
        }
        return null;
      };
      const loBounds = segSec(segs[minIdx]);
      const hiBounds = segSec(segs[maxIdx]);
      return {
        sameCard: true,
        entryId,
        text: cleanText,
        quoteRange,
        minIdx,
        maxIdx,
        audioRange: loBounds && hiBounds ? [loBounds[0], hiBounds[1]] : null,
      };
    }

    // Minimal-mock compatibility path (standalone Node VM unit tests without real DOM Range APIs)
    const startCard = typeof startEl.closest === 'function' ? startEl.closest('.entry-card[data-id]') : null;
    const endCard = typeof endEl.closest === 'function' ? endEl.closest('.entry-card[data-id]') : null;
    if (!startCard || !endCard) return null;
    const startId = startCard.dataset ? startCard.dataset.id : '';
    const endId = endCard.dataset ? endCard.dataset.id : '';
    if (!startId || !endId) return null;
    if (startCard !== endCard) {
      return { sameCard: false, entryId: startId, endEntryId: endId, text: rawText, audioRange: null };
    }
    const inStartBody = typeof startEl.closest === 'function' ? startEl.closest('.turn-txt, .p-text') : null;
    const inEndBody = typeof endEl.closest === 'function' ? endEl.closest('.turn-txt, .p-text') : null;
    if (!inStartBody || !inEndBody) return null;

    const entryId = startCard.dataset ? startCard.dataset.id : '';
    const entry = entriesById ? entriesById[entryId] : null;
    const segs = entry && Array.isArray(entry.audioSegments) ? entry.audioSegments : [];
    if (!segs.length || (entry && entry.nonContiguousAudio)) {
      return { sameCard: true, entryId, text: rawText, audioRange: null };
    }

    const indices = [];
    const sSeg = startEl.closest('[data-seg-idx]');
    const eSeg = endEl.closest('[data-seg-idx]');
    if (sSeg && sSeg.dataset && sSeg.dataset.segIdx != null && sSeg.dataset.segIdx !== '') {
      indices.push(Number(sSeg.dataset.segIdx));
    }
    if (eSeg && eSeg.dataset && eSeg.dataset.segIdx != null && eSeg.dataset.segIdx !== '') {
      indices.push(Number(eSeg.dataset.segIdx));
    }
    if (
      indices.length < 2
      && typeof startCard.querySelectorAll === 'function'
      && typeof range.intersectsNode === 'function'
    ) {
      for (const el of startCard.querySelectorAll('[data-seg-idx]')) {
        try {
          if (range.intersectsNode(el) && el.dataset && el.dataset.segIdx != null && el.dataset.segIdx !== '') {
            indices.push(Number(el.dataset.segIdx));
          }
        } catch (_) {}
      }
    }
    const validIdx = indices.filter(i => Number.isInteger(i) && i >= 0 && i < segs.length);
    if (!validIdx.length) {
      return { sameCard: true, entryId, text: rawText, audioRange: null };
    }
    const minIdx = Math.min(...validIdx);
    const maxIdx = Math.max(...validIdx);
    const segSec = seg => {
      if (!seg || typeof seg !== 'object') return null;
      const st = seg.start_ticks != null ? seg.start_ticks : seg.startTicks;
      const et = seg.end_ticks != null ? seg.end_ticks : seg.endTicks;
      if (typeof st === 'number' && typeof et === 'number' && Number.isFinite(st) && Number.isFinite(et) && st >= 0 && et >= st) {
        return [Math.round((st / 120000) * 1000) / 1000, Math.round((et / 120000) * 1000) / 1000];
      }
      if (typeof seg.startSeconds === 'number' && typeof seg.endSeconds === 'number' && Number.isFinite(seg.startSeconds) && Number.isFinite(seg.endSeconds)) {
        return [seg.startSeconds, seg.endSeconds];
      }
      return null;
    };
    const loBounds = segSec(segs[minIdx]);
    const hiBounds = segSec(segs[maxIdx]);
    return {
      sameCard: true,
      entryId,
      text: rawText,
      minIdx,
      maxIdx,
      audioRange: loBounds && hiBounds ? [loBounds[0], hiBounds[1]] : null,
    };
  }

  const TICKS_PER_SECOND = 120000;
  const AV_MODE_ORDER = ['现场实拍', '有声气口', '画外音', '坐姿采访'];
  const AV_MODE_META = {
    '现场实拍': { cls: 'av-live', label: '现场实拍' },
    '有声气口': { cls: 'av-breath', label: '有声气口' },
    '画外音': { cls: 'av-vo', label: '画外音' },
    '坐姿采访': { cls: 'av-interview', label: '坐姿采访' },
  };
  const AV_MODE_ALIASES = {
    '现场实拍': '现场实拍',
    '现场': '现场实拍',
    live: '现场实拍',
    live_action: '现场实拍',
    live_sync: '现场实拍',
    '有声气口': '有声气口',
    '气口': '有声气口',
    breath: '有声气口',
    breathing: '有声气口',
    ambient_breath: '有声气口',
    '画外音': '画外音',
    vo: '画外音',
    voiceover: '画外音',
    over_broll: '画外音',
    '坐姿采访': '坐姿采访',
    '采访': '坐姿采访',
    interview: '坐姿采访',
    seated_interview: '坐姿采访',
  };

  function normalizeAvMode(raw) {
    if (typeof raw !== 'string') return '';
    const cleaned = raw.trim();
    if (!cleaned) return '';
    return AV_MODE_ALIASES[cleaned.toLowerCase()] || AV_MODE_ALIASES[cleaned] || cleaned;
  }

  function computeAvModeSummary(entryList, baseTotalSec = 0) {
    if (!Array.isArray(entryList) || !entryList.length) return null;
    const buckets = new Map();
    let totalTaggedCount = 0;
    let taggedSeconds = 0;
    for (const e of entryList) {
      if (!e || typeof e !== 'object') continue;
      const mode = normalizeAvMode(e.avMode || e.av_mode);
      if (!mode) continue;
      totalTaggedCount += 1;
      const sec = (typeof e.exactSeconds === 'number' && Number.isFinite(e.exactSeconds) && e.exactSeconds > 0)
        ? e.exactSeconds
        : 0;
      taggedSeconds += sec;
      if (!buckets.has(mode)) {
        const meta = AV_MODE_META[mode] || { cls: 'av-other', label: mode };
        buckets.set(mode, { mode, cls: meta.cls, label: meta.label, count: 0, seconds: 0 });
      }
      const b = buckets.get(mode);
      b.count += 1;
      b.seconds += sec;
    }
    if (!totalTaggedCount) return null;
    const orderedKeys = [
      ...AV_MODE_ORDER.filter(k => buckets.has(k)),
      ...[...buckets.keys()].filter(k => !AV_MODE_ORDER.includes(k)).sort(),
    ];
    const baseSec = Number.isFinite(Number(baseTotalSec)) && Number(baseTotalSec) > 0 ? Number(baseTotalSec) : 0;
    const denomSeconds = Math.max(taggedSeconds, baseSec);
    const items = orderedKeys.map(k => {
      const b = buckets.get(k);
      const secRounded = Math.round(b.seconds * 100) / 100;
      const pct = denomSeconds > 0 ? Math.round((b.seconds / denomSeconds) * 1000) / 10 : null;
      return { ...b, seconds: secRounded, pct };
    });
    return {
      totalTaggedCount,
      taggedSeconds: Math.round(taggedSeconds * 100) / 100,
      denomSeconds: Math.round(denomSeconds * 100) / 100,
      items,
    };
  }

  function rawTicksPair(obj) {
    if (!obj || typeof obj !== 'object') return null;
    const st = obj.start_ticks != null ? obj.start_ticks : obj.startTicks;
    const et = obj.end_ticks != null ? obj.end_ticks : obj.endTicks;
    if (
      typeof st === 'number'
      && typeof et === 'number'
      && Number.isInteger(st)
      && Number.isInteger(et)
      && st >= 0
      && et > st
    ) {
      return [st, et];
    }
    return null;
  }

  function ticksRangeSec(obj) {
    const raw = rawTicksPair(obj);
    if (!raw) return null;
    return [
      Math.round((raw[0] / TICKS_PER_SECOND) * 1000) / 1000,
      Math.round((raw[1] / TICKS_PER_SECOND) * 1000) / 1000,
    ];
  }

  function singleContinuousCoverTicks(tickPairs, rawCr) {
    if (!Array.isArray(rawCr) || rawCr.length !== 1 || tickPairs.length < 2) return false;
    const cr = rawCr[0];
    if (!cr || typeof cr !== 'object') return false;
    if (!Number.isInteger(cr.first_ref) || !Number.isInteger(cr.ref_count)) return false;
    if (cr.first_ref !== 0 || cr.ref_count !== tickPairs.length) return false;
    const crTicks = rawTicksPair(cr);
    return Boolean(crTicks && crTicks[0] === tickPairs[0][0] && crTicks[1] === tickPairs[tickPairs.length - 1][1]);
  }

  function tickPairsZeroGap(tickPairs) {
    if (!tickPairs.length) return false;
    if (tickPairs.length === 1) return true;
    let runningEnd = tickPairs[0][1];
    for (let i = 1; i < tickPairs.length; i++) {
      const [st, et] = tickPairs[i];
      if (st < tickPairs[0][0] || st > runningEnd) return false;
      if (et > runningEnd) runningEnd = et;
    }
    return true;
  }

  function parseStampFallback(st) {
    const m = String(st || '').split(/[–—-]/);
    if (m.length !== 2) return null;
    const parsePart = t => String(t || '').trim().split(':').reduce((a, x) => a * 60 + parseFloat(x), 0);
    const s = parsePart(m[0]);
    const e = parsePart(m[1]);
    return Number.isFinite(s) && Number.isFinite(e) && e > s ? [Math.round(s * 1000) / 1000, Math.round(e * 1000) / 1000] : null;
  }

  function resolveEntryClipBounds(e) {
    if (!e || e.nonContiguousAudio) return null;
    if (e.type !== '同期声' && e.type !== '解说') return null;
    let coreStart = null;
    let coreEnd = null;
    let fromTicks = false;
    let refsBounds = null;

    // 0. Inspect refs[] first to match Core playback_groups() fail-closed
    if (Array.isArray(e.refs) && e.refs.length) {
      let ok = true;
      let prevS = -1;
      const sids = new Set();
      const tickPairs = [];
      for (const r of e.refs) {
        const rr = rawTicksPair(r);
        if (!rr || rr[0] < prevS) { ok = false; break; }
        prevS = rr[0];
        tickPairs.push(rr);
        if (r && r.source_id) sids.add(String(r.source_id));
      }
      if (!ok) return null;
      if (tickPairs.length) {
        const hasCr = Array.isArray(e.continuous_ranges) && e.continuous_ranges.length > 0;
        const singleGroup = (
          sids.size <= 1
          && (
            tickPairs.length === 1
            || singleContinuousCoverTicks(tickPairs, e.continuous_ranges)
            || (!hasCr && tickPairsZeroGap(tickPairs))
          )
        );
        if (!singleGroup) return null;
        let maxEnd = tickPairs[0][1];
        for (const tp of tickPairs) if (tp[1] > maxEnd) maxEnd = tp[1];
        if (maxEnd > tickPairs[0][0]) {
          refsBounds = [
            Math.round((tickPairs[0][0] / TICKS_PER_SECOND) * 1000) / 1000,
            Math.round((maxEnd / TICKS_PER_SECOND) * 1000) / 1000,
          ];
        }
      }
    }

    const directTicks = ticksRangeSec(e);
    if (directTicks) {
      coreStart = directTicks[0];
      coreEnd = directTicks[1];
      fromTicks = true;
    } else if (refsBounds) {
      coreStart = refsBounds[0];
      coreEnd = refsBounds[1];
      fromTicks = true;
    }

    if (coreStart == null && Array.isArray(e.audioSegments) && e.audioSegments.length) {
      let ok = true;
      let prevS = -1;
      const tickPairs = [];
      for (const seg of e.audioSegments) {
        const sr = rawTicksPair(seg);
        if (!sr || sr[0] < prevS) { ok = false; break; }
        prevS = sr[0];
        tickPairs.push(sr);
      }
      if (ok && tickPairs.length) {
        const hasCr = Array.isArray(e.continuous_ranges) && e.continuous_ranges.length > 0;
        const singleSegGroup = (
          tickPairs.length === 1
          || singleContinuousCoverTicks(tickPairs, e.continuous_ranges)
          || (!hasCr && tickPairsZeroGap(tickPairs))
        );
        if (!singleSegGroup) return null;
        let maxEnd = tickPairs[0][1];
        for (const tp of tickPairs) if (tp[1] > maxEnd) maxEnd = tp[1];
        if (maxEnd > tickPairs[0][0]) {
          coreStart = Math.round((tickPairs[0][0] / TICKS_PER_SECOND) * 1000) / 1000;
          coreEnd = Math.round((maxEnd / TICKS_PER_SECOND) * 1000) / 1000;
          fromTicks = true;
        }
      }
    }
    if (coreStart == null && typeof e.startSeconds === 'number' && typeof e.endSeconds === 'number' && e.endSeconds > e.startSeconds) {
      coreStart = Math.round(e.startSeconds * 1000) / 1000;
      coreEnd = Math.round(e.endSeconds * 1000) / 1000;
    } else if (coreStart == null) {
      const r = parseStampFallback(e.stamp);
      if (r) {
        coreStart = r[0];
        coreEnd = r[1];
      }
    }
    if (coreStart == null || coreEnd == null || coreEnd <= coreStart) return null;
    const start = Math.round(Math.max(0, coreStart - 2) * 1000) / 1000;
    const end = Math.round(Math.min(coreEnd + 2, start + 180) * 1000) / 1000;
    const exactEnd = Math.round(Math.min(coreEnd, coreStart + 180) * 1000) / 1000;
    const clampedCoreEnd = Math.min(coreEnd, exactEnd);
    const hasPad = (coreStart > start + 0.01) || (end > clampedCoreEnd + 0.01);
    return { start, end, coreStart, coreEnd: clampedCoreEnd, exactEnd, hasPad, fromTicks };
  }

  if (typeof window !== 'undefined') {
    window.__ROUGHCUT_REVIEW_SYNC_HELPER__ = {
      createSyncOrderTracker,
      makeConflictKey,
      reconcileBatchAck,
      refreshConflictsWithRemote,
      createTabRecoveryManager,
      resolveSelectionAudioRange,
      ticksRangeSec,
      resolveEntryClipBounds,
      normalizeAvMode,
      computeAvModeSummary,
    };
  }

  const MODE = DATA.mode === 'reference' ? 'reference' : 'review';
  const IS_REF = MODE === 'reference';
  const NOUN = IS_REF ? '笔记' : '批注';

  const STORAGE_PREFIX = 'rc_script_review:' + String(DATA.package_id || 'default');
  const KEY = STORAGE_PREFIX + ':comments';
  const DRAFT_KEY = STORAGE_PREFIX + ':drafts';
  const IMPORTED_DRAFT_KEY = STORAGE_PREFIX + ':imported_drafts';
  const DEL_KEY = STORAGE_PREFIX + ':deleted';
  const RECOVERY_BUCKET_PREFIX = STORAGE_PREFIX + ':tab_bucket:';
  const tabRecovery = createTabRecoveryManager();
  const TAB_INSTANCE_ID = tabRecovery.createInstanceId();

  // Immutable snapshot hash embedded by serve_review.py (NEVER overwritten from /api/health)
  const snapshotMetaEl = typeof document !== 'undefined' && typeof document.querySelector === 'function'
    ? document.querySelector('meta[name="roughcut-snapshot-sha"]')
    : null;
  const PAGE_SNAPSHOT_SHA = snapshotMetaEl && typeof snapshotMetaEl.getAttribute === 'function'
    ? String(snapshotMetaEl.getAttribute('content') || '').trim()
    : '';

  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
  const NUMS = ['一', '二', '三', '四', '五', '六', '七', '八', '九', '十'];
  const chNum = id => NUMS[parseInt(id, 10) - 1] || id;
  const chName = t => String(t || '').replace(/^第.+?章[｜|]\s*/, '');
  const KIND = { 同期声: '同期声', 解说: '解说', 画面: '画面建议', 字幕: '字幕卡' };
  const KCLS = { 同期声: 'voice', 解说: 'voice', 画面: 'scene', 字幕: 'title' };
  const ICON_NOTE = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3 3.5h10v7H7l-3 2.5v-2.5H3z"/></svg>';
  const ICON_BOTH = '<svg class="ic-play" viewBox="0 0 10 10"><path d="M2 1l7 4-7 4z" fill="currentColor"/></svg><svg class="ic-pause" viewBox="0 0 10 10"><path d="M2 1h2v8H2zM6 1h2v8H6z" fill="currentColor"/></svg>';

  const mmss = s => {
    const t = Math.max(0, Math.round(Number(s) || 0));
    return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, '0')}`;
  };
  const mmss1 = s => {
    const t = Math.max(0, Math.round((Number(s) || 0) * 10));
    return `${Math.floor(t / 600)}:${((t % 600) / 10).toFixed(1).padStart(4, '0')}`;
  };
  const shortTc = st => String(st || '').replace(/(\d+:\d+)\.\d+/g, '$1');
  const nowHm = () => {
    try { return new Date().toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' }); }
    catch (_) { return ''; }
  };
  const safeFileStem = str => String(str || 'roughcut_script')
    .replace(/[《》【】<>:"/\\|?*\s]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 60) || 'roughcut_script';
  const toSec = t => String(t || '').trim().split(':').reduce((a, x) => a * 60 + parseFloat(x), 0);
  const stampRange = st => {
    const m = String(st || '').split(/[–—-]/);
    if (m.length !== 2) return null;
    const s = toSec(m[0]);
    const e = toSec(m[1]);
    return Number.isFinite(s) && Number.isFinite(e) && e > s ? [s, e] : null;
  };

  let uidCounter = 0;
  function newCommentId() {
    uidCounter += 1;
    try {
      if (typeof crypto !== 'undefined' && crypto && typeof crypto.randomUUID === 'function') {
        return 'note-' + crypto.randomUUID();
      }
    } catch (_) {}
    return 'note-' + Date.now() + '-' + uidCounter + '-' + Math.random().toString(36).slice(2, 8);
  }

  const sections = Array.isArray(DATA.sections) ? DATA.sections : [];
  const entries = Array.isArray(DATA.entries) ? DATA.entries : [];
  const sectionById = Object.fromEntries(sections.map(s => [s.id, s]));
  const entById = Object.fromEntries(entries.map(e => [e.id, e]));
  const IDX = new Map(entries.map((e, i) => [e.id, i]));
  const NO = id => (IDX.has(id) ? IDX.get(id) + 1 : 0);
  const E = id => entById[id] || null;
  const totalSeconds = Number(DATA.exact_total_seconds) || 0;
  const fullTimelineSeconds = (
    typeof DATA.full_timeline_seconds === 'number'
    && Number.isFinite(DATA.full_timeline_seconds)
    && DATA.full_timeline_seconds > 0
  ) ? DATA.full_timeline_seconds : null;

  function rangeLabelFor(a, b) {
    if (!a) return '';
    const end = b || a;
    if (a === end) return `第 ${NO(a)} 段`;
    const ia = IDX.get(a);
    const ib = IDX.get(end);
    if (ia == null || ib == null) return `第 ${NO(a)} 段`;
    const lo = Math.min(ia, ib);
    const hi = Math.max(ia, ib);
    return `第 ${lo + 1}–${hi + 1} 段`;
  }

  function idsBetween(a, b) {
    const ia = IDX.get(a);
    const ib = IDX.get(b || a);
    if (ia == null) return [];
    const hi = ib == null ? ia : ib;
    const lo = Math.min(ia, hi);
    const mx = Math.max(ia, hi);
    return entries.slice(lo, mx + 1).map(e => e.id);
  }

  function normalizeQuoteRange(raw) {
    if (!raw || typeof raw !== 'object') return null;
    const s = raw.start;
    const e = raw.end;
    if (!Number.isInteger(s) || !Number.isInteger(e) || s < 0 || e <= s) return null;
    const out = { start: s, end: e };
    if (Number.isInteger(raw.occurrence) && raw.occurrence >= 0) out.occurrence = raw.occurrence;
    return out;
  }

  function normalizeComment(raw) {
    if (!raw || typeof raw !== 'object' || !raw.id) return null;
    const entryId = String(raw.entryId || '').trim();
    const endEntryId = String(raw.endEntryId || '').trim() || entryId;
    let entryIds = Array.isArray(raw.entryIds)
      ? [...new Set(raw.entryIds.map(x => String(x || '').trim()).filter(Boolean))]
      : [];
    if (!entryIds.length && entryId) {
      entryIds = IDX.has(entryId) && IDX.has(endEntryId)
        ? idsBetween(entryId, endEntryId)
        : (endEntryId !== entryId ? [entryId, endEntryId] : [entryId]);
    }
    const rLabel = String(raw.rangeLabel || '').trim() || (entryId ? rangeLabelFor(entryId, endEntryId) : '');
    const quoteStr = String(raw.quote || '');
    const norm = {
      ...raw,
      id: String(raw.id),
      entryId,
      endEntryId,
      entryIds,
      rangeLabel: rLabel,
      quote: quoteStr,
      status: String(raw.status || ''),
      text: String(raw.text || ''),
      created: String(raw.created || nowHm()),
      createdTs: Number(raw.createdTs) || Date.now(),
    };
    const qr = quoteStr ? normalizeQuoteRange(raw.quoteRange) : null;
    if (qr) norm.quoteRange = qr;
    else delete norm.quoteRange;
    return norm;
  }

  // Speaker colors (6 muted tones + neutral gray for interviewer/host)
  const spkMap = new Map();
  let spkIdx = 0;
  function spkCls(name) {
    const s = String(name || '').trim();
    if (!s) return 'sx';
    if (spkMap.has(s)) return spkMap.get(s);
    const c = /编导|记者|采访|导演|主持|旁白/.test(s) ? 'sx' : ('c' + (spkIdx++ % 6));
    spkMap.set(s, c);
    return c;
  }
  entries.forEach(e => (e.turns || []).forEach(t => spkCls(t.speaker)));

  function srcInfo(e) {
    if (!e || (!e.source && !e.original_file)) return null;
    const raw = String(e.source || '');
    const parts = raw.split('_');
    return {
      no: parts[0] || '',
      title: parts[1] || raw,
      origFile: e.original_file || null,
    };
  }

  // Core app state
  let comments = [];
  let drafts = {};                // Server legacy drafts (when online) or localStorage drafts (when offline)
  let importedLegacyDrafts = {};  // Online JSON-imported legacy drafts (isolated from server state.drafts)
  let deletedIds = [];
  let draftClearedRev = {};

  let apiUrl = '';
  let serverOnline = false;
  let serverMode = 'offline';
  let audioEnabled = false;
  let transcriptsEnabled = false;
  let snapshotStale = false;
  let syncTimer = null;

  let selA = null;
  let selB = null;
  let filter = 'all';
  let avModeFilter = '';
  let query = '';
  let qComposing = false;
  let noteComposing = false;
  let editingId = null;
  let pendingQuote = '';
  let pendingQuoteRange = null;
  let pendingQuoteSourceId = '';
  let pendingQuoteSourceEndId = '';
  let pendingQuoteAuto = false;
  let recentQuoteTargetId = '';
  let recentQuoteTargetEntryId = '';
  let pendingEditQuoteForId = '';
  let pendingEditQuoteText = '';
  let pendingEditQuoteRange = null;
  let selRangeAuto = false;
  let skipNextCollapseQuoteClear = false;
  let suppressAutoQuoteKey = '';
  let pendingScriptRerender = false;
  let lastPointerDownInAside = false;
  let pointerSelecting = false;
  let curCh = sections.length ? sections[0].id : '';
  let lastDeleted = null;

  // Monotonic server-revision sync state & serialized POST queue
  const orderTracker = createSyncOrderTracker();
  let reqSeqCounter = 0;
  let postInFlight = false;
  let postQueued = false;
  const dirtyCommentUpserts = new Map();  // id -> { op, baseRev, editGen }
  const dirtyCommentDeletes = new Set();  // id
  const dirtyDraftUpserts = new Map();    // entryId -> { text, status, quote, baseRev, editGen }
  const dirtyDraftClears = new Map();     // entryId -> { baseRev, editGen }
  const dirtyDraftConverts = new Map();   // entryId -> { op, editGen }
  const pendingImportedConverts = new Map(); // commentId -> entryId
  const convertingLegacyKeys = new Set(); // `${source}:${entryId}` while conversion is in-flight
  let editGenCounter = 0;
  let lastRemoteSnapshot = null;
  let unresolvedConflicts = [];

  const selRange = () => {
    if (!selA || !IDX.has(selA)) return null;
    const a = IDX.get(selA);
    const b = IDX.has(selB) ? IDX.get(selB) : a;
    return a <= b ? [selA, selB || selA] : [selB, selA];
  };
  const isSingle = () => !!(selA && (!selB || selA === selB));
  const inSel = id => {
    const r = selRange();
    if (!r || !IDX.has(id)) return false;
    return IDX.get(r[0]) <= IDX.get(id) && IDX.get(id) <= IDX.get(r[1]);
  };
  const commentCovers = (n, id) => {
    if (!n || !id) return false;
    if (Array.isArray(n.entryIds) && n.entryIds.length) return n.entryIds.includes(id);
    const ia = IDX.get(n.entryId);
    const ib = IDX.get(n.endEntryId || n.entryId);
    const ii = IDX.get(id);
    if (ia == null || ii == null) return n.entryId === id;
    const lo = Math.min(ia, ib == null ? ia : ib);
    const hi = Math.max(ia, ib == null ? ia : ib);
    return lo <= ii && ii <= hi;
  };
  const notesOn = id => comments.filter(n => commentCovers(n, id));
  const NOTE = id => comments.find(n => n.id === id) || null;

  function currentDraftServerRev(entryId) {
    const dRev = drafts[entryId] && Number.isInteger(drafts[entryId].rev) ? drafts[entryId].rev : 0;
    const cRev = Number.isInteger(draftClearedRev[entryId]) ? draftClearedRev[entryId] : 0;
    return Math.max(dRev, cRev);
  }
  function currentCommentServerRev(commentId) {
    const c = NOTE(commentId);
    return c && Number.isInteger(c.rev) ? c.rev : 0;
  }
  function hasPendingOps() {
    return (
      dirtyCommentUpserts.size > 0
      || dirtyCommentDeletes.size > 0
      || dirtyDraftUpserts.size > 0
      || dirtyDraftClears.size > 0
      || dirtyDraftConverts.size > 0
    );
  }

  function updateHeaderSaveState() {
    const hmeta = $('hmeta');
    const saveText = $('saveText');
    if (!hmeta || !saveText) return;
    hmeta.classList.remove('online', 'saving', 'warn');
    if (snapshotStale) {
      hmeta.classList.add('warn');
      saveText.textContent = '台本已更新，请刷新';
      return;
    }
    if (unresolvedConflicts.length > 0) {
      hmeta.classList.add('warn');
      saveText.textContent = '存在并发冲突待处理';
      return;
    }
    if (apiUrl) {
      if (postInFlight) {
        hmeta.classList.add('saving');
        saveText.textContent = '保存中…';
      } else if (postQueued || hasPendingOps()) {
        hmeta.classList.add('saving');
        saveText.textContent = serverOnline ? '待同步' : '待同步（离线暂存）';
      } else if (!serverOnline) {
        hmeta.classList.add('warn');
        saveText.textContent = '待同步';
      } else {
        hmeta.classList.add('online');
        saveText.textContent = '已保存';
      }
      return;
    }
    saveText.textContent = '离线暂存';
  }

  function initChrome() {
    if ($('headerMode')) $('headerMode').textContent = IS_REF ? '定版对照' : '台本';
    if ($('headerTitle')) $('headerTitle').textContent = DATA.title || '台本审阅';
    if ($('headerVersion')) $('headerVersion').textContent = DATA.version_badge || DATA.version || '';

    const tr = Array.isArray(DATA.target_range_seconds) && DATA.target_range_seconds.length === 2
      ? DATA.target_range_seconds : null;
    const st = { within_target: '达标', under_target: '偏短', over_target: '超长' }[DATA.duration_status] || '';
    if ($('hmetaSummary')) {
      const fullPart = fullTimelineSeconds !== null ? ` · 全线 ${mmss1(fullTimelineSeconds)}` : '';
      $('hmetaSummary').textContent = `总长 ${mmss1(totalSeconds)}${fullPart}${tr ? ` · 目标 ${mmss(tr[0])}–${mmss(tr[1])}` : ''}${st ? ' · ' + st : ''}`;
    }

    if ($('filterNoteLabel')) $('filterNoteLabel').textContent = `有${NOUN}`;
    if ($('copyMd')) $('copyMd').textContent = `复制全部${NOUN}`;
    if ($('exportMd')) $('exportMd').textContent = `导出${NOUN} Markdown`;
    if ($('exportJson')) $('exportJson').textContent = `导出${NOUN} JSON`;
    if ($('importBtn')) $('importBtn').textContent = `导入${NOUN} JSON…`;
    if ($('fbQuote')) $('fbQuote').textContent = `引用到${NOUN}`;

    const introLines = Array.isArray(DATA.intro_summary) && DATA.intro_summary.length
      ? DATA.intro_summary
      : [IS_REF
          ? '本页同期声与当前已定版粗剪时间线一一对应，仅供精剪与上字幕对照参考；底层原始转录与剪点原封未改。'
          : '点击中间任意段落即可在右侧直接写批注，边写边保存；展示层发言人前缀与校字不改动 Roughcut 底层原始转录与剪点。'];
    if ($('briefSummaryText')) {
      $('briefSummaryText').textContent = `${DATA.version || '台本审阅版'} · ${entries.length} 段`;
    }
    if ($('briefBody')) {
      $('briefBody').innerHTML = introLines.map(p => `<p>${esc(p)}</p>`).join('');
    }
    const footerLines = Array.isArray(DATA.footer_notes) && DATA.footer_notes.length
      ? DATA.footer_notes
      : ['展示层发言人前缀与校字标注仅供审稿参考，不改动 Roughcut 底层原转录与剪点。'];
    if ($('pageFooter')) {
      $('pageFooter').innerHTML = footerLines.map(l => esc(l)).join('<br>');
    }
    updateHeaderSaveState();
  }

  /* ---------- Search & Filtering ---------- */
  function normQuery(raw) {
    return String(raw || '').trim().replace(/[。，！？、.!?,;；：:]+$/g, '').trim();
  }
  function matchQuery(e, rawQ) {
    const q = normQuery(rawQ);
    if (!q) return true;
    const m = q.match(/^#?(\d+)(?:\s*[-–—~到]\s*(\d+))?$/);
    if (m) {
      const a = +m[1];
      const b = +(m[2] || m[1]);
      const no = NO(e.id);
      return no >= Math.min(a, b) && no <= Math.max(a, b);
    }
    const tokens = q.toLowerCase().split(/\s+/).filter(Boolean);
    const speakers = (e.turns || []).map(t => t.speaker).join(' ');
    const body = (e.turns || []).map(t => t.text).join(' ');
    const avm = normalizeAvMode(e.avMode || e.av_mode);
    const hay = [speakers, body, e.text, e.rawText, e.id, e.draftBlockId, e.person, e.checkNote, e.source, e.original_file, avm].join(' ').toLowerCase();
    return tokens.every(tok => hay.includes(tok));
  }
  function visible(e) {
    if (filter === 'note' && !notesOn(e.id).length) return false;
    if (filter === 'check' && !(e.audioCheck || (Array.isArray(e.corrections) && e.corrections.length))) return false;
    if (avModeFilter && normalizeAvMode(e.avMode || e.av_mode) !== avModeFilter) return false;
    return matchQuery(e, query);
  }
  function highlightText(rawText) {
    const escaped = esc(rawText);
    const q = normQuery(query);
    if (!q || /^#?\d+(?:\s*[-–—~到]\s*\d+)?$/.test(q)) return escaped;
    const tokens = [...new Set(q.split(/\s+/).filter(Boolean))].sort((a, b) => b.length - a.length);
    if (!tokens.length) return escaped;
    const re = new RegExp('(' + tokens.map(t => esc(t).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')', 'gi');
    return escaped.replace(re, '<mark class="hl">$1</mark>');
  }

  /* ---------- Real Audio Player (/api/audio) ---------- */
  let player = null;
  let audioEl = null;
  let liveSelRange = null;
  let audioSessionSeq = 0;
  let activeMetaCleanup = null;
  let subStopTimer = null;

  function clearPendingAudioMeta() {
    if (activeMetaCleanup) {
      try { activeMetaCleanup(); } catch (_) {}
      activeMetaCleanup = null;
    }
  }

  function clearSubStopTimer() {
    if (subStopTimer !== null) {
      clearTimeout(subStopTimer);
      subStopTimer = null;
    }
  }

  function scheduleSubStopTimer(expectedSeq) {
    clearSubStopTimer();
    if (!player || player.paused || !player.customSub) return;
    const remainSec = player.stopAt - player.pos;
    if (remainSec <= 0.005) {
      if (audioEl && typeof audioEl.pause === 'function') {
        try { audioEl.pause(); } catch (_) {}
      }
      player.paused = true;
      player.pos = player.stopAt;
      syncPlayerUI();
      return;
    }
    subStopTimer = setTimeout(() => {
      subStopTimer = null;
      if (expectedSeq !== audioSessionSeq || !player || player.paused || !player.customSub) return;
      if (audioEl) {
        const absPos = player.mediaOrigin + (Number(audioEl.currentTime) || 0);
        if (absPos < player.stopAt - 0.015) {
          player.pos = absPos;
          scheduleSubStopTimer(expectedSeq);
          return;
        }
        if (typeof audioEl.pause === 'function') {
          try { audioEl.pause(); } catch (_) {}
        }
      }
      player.paused = true;
      player.pos = player.stopAt;
      syncPlayerUI();
    }, Math.max(8, Math.round(remainSec * 1000)));
  }

  function ensureAudioElement() {
    if (audioEl) return audioEl;
    if (typeof Audio === 'function') {
      audioEl = new Audio();
    } else if (typeof document !== 'undefined' && typeof document.createElement === 'function') {
      audioEl = document.createElement('audio');
    }
    if (audioEl && typeof audioEl.addEventListener === 'function') {
      audioEl.addEventListener('timeupdate', () => {
        if (!player || player.paused) return;
        const streamEnd = player.usePadded ? player.end : player.exactEnd;
        const absPos = player.mediaOrigin + (Number(audioEl.currentTime) || 0);
        player.pos = Math.min(streamEnd, Math.max(player.mediaOrigin, absPos));
        const needsClientStop = player.customSub || (player.stopAt < streamEnd - 0.01);
        if (needsClientStop && player.pos >= player.stopAt - 0.015) {
          clearSubStopTimer();
          audioEl.pause();
          player.paused = true;
          player.pos = player.stopAt;
        } else if (player.customSub) {
          scheduleSubStopTimer(audioSessionSeq);
        }
        syncPlayerUI();
      });
      audioEl.addEventListener('ended', () => {
        clearSubStopTimer();
        if (!player) return;
        player.paused = true;
        player.pos = player.stopAt;
        syncPlayerUI();
      });
      audioEl.addEventListener('error', () => {
        clearSubStopTimer();
        if (!player) return;
        player.paused = true;
        syncPlayerUI();
        recheckHealthAfterAudioError();
      });
    }
    return audioEl;
  }

  async function recheckHealthAfterAudioError() {
    if (typeof fetch !== 'function') {
      toast('原声暂不可用');
      return;
    }
    try {
      const hRes = await fetch('/api/health', { cache: 'no-store' });
      if (hRes.ok) {
        const h = await hRes.json();
        if (
          (h.package_id && h.package_id !== DATA.package_id)
          || (PAGE_SNAPSHOT_SHA && h.snapshot_sha12 && h.snapshot_sha12 !== PAGE_SNAPSHOT_SHA)
        ) {
          markSnapshotStale();
          return;
        }
      }
    } catch (_) {}
    toast('原声暂不可用（素材离线或切片失败）');
  }

  function markSnapshotStale() {
    snapshotStale = true;
    audioEnabled = false;
    stopPlayer();
    updateHeaderSaveState();
    if (!syncAudioControlsInPlace()) renderScript(false);
    toast('台本已更新到新版本，请刷新页面');
  }

  function clipBounds(e) {
    return resolveEntryClipBounds(e);
  }

  function canPlayEntry(e) {
    return Boolean(audioEnabled && !snapshotStale && PAGE_SNAPSHOT_SHA && clipBounds(e));
  }

  function audioUrlFor(entryId, usePadded = false) {
    const base = `/api/audio?package_id=${encodeURIComponent(DATA.package_id)}&v=${encodeURIComponent(PAGE_SNAPSHOT_SHA)}&entry=${encodeURIComponent(entryId)}`;
    return usePadded ? base : `${base}&mode=exact`;
  }

  function playerEl(id) { return $('pl-' + id); }

  function syncPlayerUI() {
    if (!player) return;
    const el = playerEl(player.id);
    if (!el || typeof el.querySelector !== 'function') return;
    const dur = Math.max(0.1, player.end - player.start);
    const playL = Math.max(0, Math.min(1, (player.playStart - player.start) / dur));
    const posR = Math.max(playL, Math.min(1, (player.pos - player.start) / dur));
    el.classList.toggle('playing', !player.paused);
    el.classList.toggle('has-sub', Boolean(player.customSub));
    const curEl = el.querySelector('.pl-cur');
    const endEl = el.querySelector('.pl-end');
    const fillEl = el.querySelector('.pl-fill');
    if (curEl) curEl.textContent = mmss1(player.pos);
    if (endEl) endEl.textContent = mmss1(player.stopAt);
    if (fillEl) {
      fillEl.style.left = (playL * 100).toFixed(2) + '%';
      fillEl.style.width = ((posR - playL) * 100).toFixed(2) + '%';
    }
    const sub = el.querySelector('.pl-sub');
    if (sub) {
      if (player.subStart != null && player.subEnd != null) {
        const l = Math.max(0, Math.min(1, (player.subStart - player.start) / dur));
        const r = Math.max(l, Math.min(1, (player.subEnd - player.start) / dur));
        sub.style.left = (l * 100).toFixed(2) + '%';
        sub.style.width = ((r - l) * 100).toFixed(2) + '%';
        sub.style.display = '';
      } else {
        sub.style.display = 'none';
      }
    }
    const tag = el.querySelector('.pl-tag');
    if (tag) {
      let nextTag = '精确剪点';
      if (player.customSub) {
        nextTag = `${esc(player.tag)} ${mmss1(player.subStart)}–${mmss1(player.subEnd)}<button type="button" data-clearsub="${esc(player.id)}" title="恢复精确剪点播放">×</button>`;
      } else if (player.padMode) {
        nextTag = `含前后 2s<button type="button" class="pl-pad-btn" data-togglepad="${esc(player.id)}" title="切回精确剪点范围">精确剪点</button>`;
      } else if (player.hasPad) {
        nextTag = `精确剪点<button type="button" class="pl-pad-btn" data-togglepad="${esc(player.id)}" title="切换试听含前后 2 秒缓冲">+前后2s</button>`;
      }
      if (tag.dataset.last !== nextTag) {
        tag.innerHTML = nextTag;
        tag.dataset.last = nextTag;
      }
    }
  }

  function stopPlayer() {
    audioSessionSeq += 1;
    clearPendingAudioMeta();
    clearSubStopTimer();
    if (audioEl && typeof audioEl.pause === 'function') {
      try { audioEl.pause(); } catch (_) {}
    }
    if (!player) return;
    const prevId = player.id;
    const el = playerEl(prevId);
    player = null;
    if (el && el.classList) {
      el.classList.remove('playing', 'has-sub');
      const e = E(prevId);
      const b = clipBounds(e);
      if (b && typeof el.querySelector === 'function') {
        const dur = Math.max(0.1, b.end - b.start);
        const subL = ((b.coreStart - b.start) / dur * 100).toFixed(2);
        const subW = ((b.coreEnd - b.coreStart) / dur * 100).toFixed(2);
        const curEl = el.querySelector('.pl-cur');
        const endEl = el.querySelector('.pl-end');
        const fillEl = el.querySelector('.pl-fill');
        const subEl = el.querySelector('.pl-sub');
        const tagEl = el.querySelector('.pl-tag');
        if (curEl) curEl.textContent = mmss1(b.coreStart);
        if (endEl) endEl.textContent = mmss1(b.coreEnd);
        if (fillEl) {
          fillEl.style.left = subL + '%';
          fillEl.style.width = '0%';
        }
        if (subEl) {
          subEl.style.left = subL + '%';
          subEl.style.width = subW + '%';
          subEl.style.display = '';
        }
        if (tagEl) {
          const defaultTag = b.hasPad
            ? `精确剪点<button type="button" class="pl-pad-btn" data-togglepad="${esc(prevId)}" title="切换试听含前后 2 秒缓冲">+前后2s</button>`
            : '精确剪点';
          tagEl.innerHTML = defaultTag;
          if (tagEl.dataset) tagEl.dataset.last = defaultTag;
        }
      }
    }
  }

  function ensurePlayer(id) {
    if (player && player.id === id) return player;
    stopPlayer();
    const e = E(id);
    if (!canPlayEntry(e)) return null;
    const b = clipBounds(e);
    if (!b) return null;
    player = {
      id,
      start: b.start,
      end: b.end,
      coreStart: b.coreStart,
      coreEnd: b.coreEnd,
      exactEnd: b.exactEnd,
      hasPad: Boolean(b.hasPad),
      usePadded: false,
      mediaOrigin: b.coreStart,
      pos: b.coreStart,
      paused: true,
      playStart: b.coreStart,
      stopAt: b.coreEnd,
      subStart: b.coreStart,
      subEnd: b.coreEnd,
      customSub: false,
      padMode: false,
      tag: '',
    };
    return player;
  }

  function resetSubRange(id) {
    const p = ensurePlayer(id);
    const b = clipBounds(E(id));
    if (!p || !b) return;
    const hadPendingLoad = Boolean(activeMetaCleanup);
    const wasActive = !p.paused || hadPendingLoad;
    const prevPadded = p.usePadded;
    clearSubStopTimer();
    if (prevPadded || hadPendingLoad) {
      audioSessionSeq += 1;
      clearPendingAudioMeta();
    }
    p.playStart = b.coreStart;
    p.stopAt = b.coreEnd;
    p.subStart = b.coreStart;
    p.subEnd = b.coreEnd;
    p.customSub = false;
    p.padMode = false;
    p.usePadded = false;
    p.mediaOrigin = b.coreStart;
    p.tag = '';
    if (p.pos < p.playStart || p.pos > p.stopAt) p.pos = p.playStart;
    if (wasActive && (prevPadded || hadPendingLoad)) {
      startAudioPlayback();
      return;
    }
    syncPlayerUI();
  }

  function togglePadMode(id) {
    const p = ensurePlayer(id);
    const b = clipBounds(E(id));
    if (!p || !b || !b.hasPad) return;
    const wasActive = !p.paused || Boolean(activeMetaCleanup);
    audioSessionSeq += 1;
    clearPendingAudioMeta();
    clearSubStopTimer();
    p.padMode = !p.padMode;
    p.customSub = false;
    p.tag = '';
    p.usePadded = p.padMode;
    p.mediaOrigin = p.usePadded ? b.start : b.coreStart;
    p.playStart = p.padMode ? b.start : b.coreStart;
    p.stopAt = p.padMode ? b.end : b.coreEnd;
    p.subStart = b.coreStart;
    p.subEnd = b.coreEnd;
    if (p.paused) {
      p.pos = p.playStart;
    } else if (p.pos < p.playStart || p.pos > p.stopAt) {
      p.pos = p.playStart;
    }
    if (wasActive) {
      startAudioPlayback();
      return;
    }
    if (audioEl && audioEl.dataset && audioEl.dataset.url === audioUrlFor(id, p.usePadded)) {
      try { audioEl.currentTime = Math.max(0, p.pos - p.mediaOrigin); } catch (_) {}
    }
    syncPlayerUI();
  }

  function startAudioPlayback() {
    if (!player) return;
    const a = ensureAudioElement();
    if (!a) return;
    const seq = ++audioSessionSeq;
    clearPendingAudioMeta();
    clearSubStopTimer();
    const targetId = player.id;
    const url = audioUrlFor(targetId, Boolean(player.usePadded));
    const offsetSec = Math.max(0, player.pos - player.mediaOrigin);
    const needLoad = a.dataset && a.dataset.url !== url;
    if (needLoad) {
      a.dataset.url = url;
      a.src = url;
    }
    const isStale = () => (
      seq !== audioSessionSeq
      || !player
      || player.id !== targetId
      || url !== audioUrlFor(player.id, Boolean(player.usePadded))
      || (a.dataset && a.dataset.url !== url)
    );
    const seekAndPlay = () => {
      if (isStale()) return;
      try { a.currentTime = offsetSec; } catch (_) {}
      player.paused = false;
      syncPlayerUI();
      if (player.customSub) scheduleSubStopTimer(seq);
      const pr = a.play && a.play();
      if (pr && typeof pr.catch === 'function') {
        pr.catch(() => {
          if (isStale()) return;
          clearSubStopTimer();
          if (player) { player.paused = true; syncPlayerUI(); }
        });
      }
    };
    if (a.readyState < 1 && typeof a.addEventListener === 'function') {
      player.paused = true;
      syncPlayerUI();
      const cleanup = () => {
        if (typeof a.removeEventListener === 'function') {
          a.removeEventListener('loadedmetadata', onMeta);
        }
      };
      const onMeta = () => {
        cleanup();
        if (activeMetaCleanup === cleanup) activeMetaCleanup = null;
        if (isStale()) return;
        seekAndPlay();
      };
      activeMetaCleanup = cleanup;
      a.addEventListener('loadedmetadata', onMeta);
      if (needLoad) {
        try { a.load(); } catch (_) {}
      }
    } else {
      seekAndPlay();
    }
  }

  function playSegment(id, segStart, segEnd, tag) {
    const p = ensurePlayer(id);
    const b = clipBounds(E(id));
    if (!p || !b) return;
    const needsPad = (segStart < b.coreStart - 0.01) || (segEnd > b.exactEnd + 0.01);
    p.usePadded = needsPad;
    p.mediaOrigin = needsPad ? b.start : b.coreStart;
    const minBound = needsPad ? b.start : b.coreStart;
    const maxBound = needsPad ? b.end : b.exactEnd;
    p.playStart = Math.max(minBound, segStart);
    p.stopAt = Math.min(maxBound, Math.max(p.playStart + 0.1, segEnd));
    p.pos = p.playStart;
    p.subStart = p.playStart;
    p.subEnd = p.stopAt;
    p.customSub = true;
    p.padMode = false;
    p.tag = tag || '选区';
    startAudioPlayback();
  }

  function togglePlay(id) {
    if (liveSelRange && liveSelRange.entryId === id && liveSelRange.audioRange) {
      const rng = liveSelRange.audioRange;
      liveSelRange = null;
      playSegment(id, rng[0], rng[1], '选区');
      return;
    }
    const p = ensurePlayer(id);
    if (!p) return;
    if (!p.paused || Boolean(activeMetaCleanup)) {
      audioSessionSeq += 1;
      clearPendingAudioMeta();
      clearSubStopTimer();
      if (audioEl && typeof audioEl.pause === 'function') audioEl.pause();
      p.paused = true;
      syncPlayerUI();
    } else {
      if (p.pos >= p.stopAt - 0.05 || p.pos < p.playStart - 0.05) p.pos = p.playStart;
      startAudioPlayback();
    }
  }

  function seekByRatio(id, ratio, autoPlay) {
    const p = ensurePlayer(id);
    if (!p) return;
    const b = clipBounds(E(id));
    const clamped = Math.max(0, Math.min(1, ratio));
    const target = p.start + (p.end - p.start) * clamped;
    const inPadZone = Boolean(b && (target < b.coreStart - 0.01 || target > b.coreEnd + 0.01));
    const prevPadded = p.usePadded;
    const hadPendingLoad = Boolean(activeMetaCleanup);
    const wasActive = !p.paused || hadPendingLoad;
    clearSubStopTimer();
    if (inPadZone) {
      p.padMode = true;
      p.usePadded = true;
      p.mediaOrigin = p.start;
      p.customSub = false;
      p.tag = '';
      p.playStart = p.start;
      p.stopAt = p.end;
      if (b) { p.subStart = b.coreStart; p.subEnd = b.coreEnd; }
    } else if (p.customSub && (target < p.subStart || target > p.subEnd)) {
      p.customSub = false;
      p.tag = '';
      p.padMode = false;
      p.usePadded = false;
      if (b) {
        p.mediaOrigin = b.coreStart;
        p.playStart = b.coreStart;
        p.stopAt = b.coreEnd;
        p.subStart = b.coreStart;
        p.subEnd = b.coreEnd;
      }
    }
    p.pos = target;
    if (prevPadded !== p.usePadded || hadPendingLoad) {
      audioSessionSeq += 1;
      clearPendingAudioMeta();
    }
    if (wasActive && (prevPadded !== p.usePadded || hadPendingLoad)) {
      startAudioPlayback();
      return;
    }
    const curUrl = audioUrlFor(id, Boolean(p.usePadded));
    if (audioEl && audioEl.dataset && audioEl.dataset.url === curUrl) {
      try { audioEl.currentTime = Math.max(0, target - p.mediaOrigin); } catch (_) {}
      if (!p.paused && p.customSub) scheduleSubStopTimer(audioSessionSeq);
    }
    syncPlayerUI();
    if (autoPlay && p.paused) startAudioPlayback();
  }

  function seekByDelta(deltaSec) {
    if (!isSingle()) return;
    const e = E(selA);
    if (!canPlayEntry(e)) return;
    const p = ensurePlayer(e.id);
    if (!p) return;
    const b = clipBounds(e);
    const prevPadded = p.usePadded;
    const hadPendingLoad = Boolean(activeMetaCleanup);
    const wasActive = !p.paused || hadPendingLoad;
    clearSubStopTimer();
    p.pos = Math.max(p.start, Math.min(p.end, p.pos + deltaSec));
    if (b && (p.pos < b.coreStart - 0.01 || p.pos > b.coreEnd + 0.01)) {
      p.padMode = true;
      p.usePadded = true;
      p.mediaOrigin = p.start;
      p.customSub = false;
      p.tag = '';
      p.playStart = p.start;
      p.stopAt = p.end;
      p.subStart = b.coreStart;
      p.subEnd = b.coreEnd;
    } else if (p.customSub && (p.pos < p.subStart || p.pos > p.subEnd)) {
      p.customSub = false;
      p.tag = '';
      p.padMode = false;
      p.usePadded = false;
      if (b) {
        p.mediaOrigin = b.coreStart;
        p.playStart = b.coreStart;
        p.stopAt = b.coreEnd;
        p.subStart = b.coreStart;
        p.subEnd = b.coreEnd;
      } else {
        p.mediaOrigin = p.start;
        p.playStart = p.start;
        p.stopAt = p.end;
      }
    }
    if (prevPadded !== p.usePadded || hadPendingLoad) {
      audioSessionSeq += 1;
      clearPendingAudioMeta();
    }
    if (wasActive && (prevPadded !== p.usePadded || hadPendingLoad)) {
      startAudioPlayback();
      return;
    }
    const curUrl = audioUrlFor(e.id, Boolean(p.usePadded));
    if (audioEl && audioEl.dataset && audioEl.dataset.url === curUrl) {
      try { audioEl.currentTime = Math.max(0, p.pos - p.mediaOrigin); } catch (_) {}
      if (!p.paused && p.customSub) scheduleSubStopTimer(audioSessionSeq);
    }
    syncPlayerUI();
  }

  /* ---------- Entry Body Rendering (with data-seg-idx for real audioSegments) ---------- */
  function segmentsMatchDisplayText(displayText, segs) {
    if (!Array.isArray(segs) || !segs.length) return false;
    if (!segs.every(s => s && typeof s.text === 'string' && s.text.length > 0)) return false;
    return segs.map(s => s.text).join('') === String(displayText ?? '');
  }

  function renderEntryBody(e) {
    const segs = Array.isArray(e.audioSegments) && e.audioSegments.length ? e.audioSegments : null;
    if ((e.type === '同期声' || e.type === '解说') && Array.isArray(e.turns) && e.turns.length) {
      if (segs && segs.length === e.turns.length) {
        return `<div class="turns">${e.turns.map((t, i) => (
          `<span class="spk ${spkCls(t.speaker)}">${highlightText(t.speaker)}</span><span class="turn-txt" data-seg-idx="${i}">${highlightText(t.text)}</span>`
        )).join('')}</div>`;
      }
      if (segs && e.turns.length === 1 && segmentsMatchDisplayText(e.turns[0].text, segs)) {
        const inner = segs.map((s, i) => `<span class="seg-span" data-seg-idx="${i}">${highlightText(s.text)}</span>`).join('');
        return `<div class="turns"><span class="spk ${spkCls(e.turns[0].speaker)}">${highlightText(e.turns[0].speaker)}</span><span class="turn-txt">${inner}</span></div>`;
      }
      if (segs && e.turns.length === 1 && segs.length === 1) {
        return `<div class="turns"><span class="spk ${spkCls(e.turns[0].speaker)}">${highlightText(e.turns[0].speaker)}</span><span class="turn-txt" data-seg-idx="0">${highlightText(e.turns[0].text)}</span></div>`;
      }
      return `<div class="turns">${e.turns.map(t => (
        `<span class="spk ${spkCls(t.speaker)}">${highlightText(t.speaker)}</span><span class="turn-txt">${highlightText(t.text)}</span>`
      )).join('')}</div>`;
    }
    if (segs && segmentsMatchDisplayText(e.text, segs)) {
      return `<div class="p-text">${segs.map((s, i) => `<span class="seg-span" data-seg-idx="${i}">${highlightText(s.text)}</span>`).join('')}</div>`;
    }
    if (segs && segs.length === 1) {
      return `<div class="p-text" data-seg-idx="0">${highlightText(e.text)}</div>`;
    }
    return `<div class="p-text">${highlightText(e.text)}</div>`;
  }

  function playerHTML(e) {
    const b = clipBounds(e);
    if (!b) return '';
    const dur = Math.max(0.1, b.end - b.start);
    const subL = ((b.coreStart - b.start) / dur * 100).toFixed(2);
    const subW = ((b.coreEnd - b.coreStart) / dur * 100).toFixed(2);
    const tagHtml = b.hasPad
      ? `精确剪点<button type="button" class="pl-pad-btn" data-togglepad="${esc(e.id)}" title="切换试听含前后 2 秒缓冲">+前后2s</button>`
      : '精确剪点';
    return `<div class="player" id="pl-${esc(e.id)}" data-pid="${esc(e.id)}">
        <button type="button" class="pl-btn" data-toggle="${esc(e.id)}" title="播放 / 暂停（空格）">${ICON_BOTH}</button>
        <span class="pl-cur">${mmss1(b.coreStart)}</span>
        <span class="pl-track" data-track="${esc(e.id)}" title="点击或拖动跳转，← → 进退 2 秒"><span class="pl-bar"><span class="pl-sub" style="left:${subL}%;width:${subW}%"></span><span class="pl-fill" style="left:${subL}%;width:0%"></span></span></span>
        <span class="pl-end">${mmss1(b.coreEnd)}</span>
        <span class="pl-tag">${tagHtml}</span>
      </div>`;
  }

  function syncAudioControlsInPlace() {
    if (typeof document.querySelectorAll !== 'function') return false;
    const domCards = [...document.querySelectorAll('.entry-card[data-id]')];
    if (!domCards.length) return false;
    for (const card of domCards) {
      const id = card.dataset && card.dataset.id;
      const e = E(id);
      if (!e) continue;
      const playable = canPlayEntry(e);
      const existingPlayer = typeof card.querySelector === 'function' ? card.querySelector('.player') : null;
      let detail = typeof card.querySelector === 'function' ? card.querySelector('.p-detail') : null;
      if (playable) {
        if (!existingPlayer) {
          const pHtml = playerHTML(e);
          if (pHtml) {
            if (!detail && typeof document.createElement === 'function') {
              detail = document.createElement('div');
              detail.className = 'p-detail';
              card.appendChild(detail);
            }
            if (detail && typeof detail.insertAdjacentHTML === 'function') {
              detail.insertAdjacentHTML('afterbegin', pHtml);
            }
          }
        }
      } else if (existingPlayer && typeof existingPlayer.remove === 'function') {
        existingPlayer.remove();
        if (detail && detail.children && !detail.children.length && typeof detail.remove === 'function') {
          detail.remove();
        }
      }
      if (typeof card.querySelectorAll === 'function') {
        for (const ln of card.querySelectorAll('.orig .ln')) {
          if (ln && ln.classList) ln.classList.toggle('playable', playable);
        }
      }
    }
    if (player) syncPlayerUI();
    return true;
  }

  function hasLiveScriptSelection() {
    const sel = typeof getSelection === 'function' ? getSelection() : null;
    if (!sel || typeof sel.rangeCount !== 'number' || sel.rangeCount < 1) return false;
    const range = typeof sel.getRangeAt === 'function' ? sel.getRangeAt(0) : null;
    if (!range || range.collapsed) return false;
    const scriptEl = $('script');
    if (!scriptEl || typeof scriptEl.contains !== 'function') return false;
    const toEl = n => (n ? (n.nodeType === 1 ? n : n.parentElement) : null);
    const sEl = toEl(range.startContainer);
    const eEl = toEl(range.endContainer);
    return Boolean((sEl && scriptEl.contains(sEl)) || (eEl && scriptEl.contains(eEl)));
  }

  function flushPendingScriptRerender() {
    if (!pendingScriptRerender) return;
    pendingScriptRerender = false;
    renderScript(false);
  }

  function syncScriptBadgesInPlace() {
    if (typeof document.querySelectorAll !== 'function') return false;
    const domCards = [...document.querySelectorAll('.entry-card[data-id]')];
    if (!domCards.length) return false;
    const desiredIds = entries.filter(visible).map(e => e.id);
    const mountedIds = domCards.map(el => el.dataset && el.dataset.id);
    const listMatches = desiredIds.length === mountedIds.length && desiredIds.every((id, i) => id === mountedIds[i]);
    if (!listMatches) {
      if (hasLiveScriptSelection()) {
        pendingScriptRerender = true;
      } else {
        pendingScriptRerender = false;
        renderScript(false);
        return true;
      }
    } else {
      pendingScriptRerender = false;
    }
    for (const card of domCards) {
      const id = card.dataset && card.dataset.id;
      const n = notesOn(id).length;
      if (card.classList) card.classList.toggle('has-note', n > 0);
      const right = typeof card.querySelector === 'function' ? card.querySelector('.p-right') : null;
      if (!right) continue;
      const badge = typeof right.querySelector === 'function' ? right.querySelector('.p-notes') : null;
      if (n > 0) {
        const badgeHtml = `${ICON_NOTE}${n}`;
        if (badge) {
          badge.title = `${n} 条${NOUN}`;
          if (badge.innerHTML !== badgeHtml) badge.innerHTML = badgeHtml;
        } else if (typeof right.insertAdjacentHTML === 'function') {
          right.insertAdjacentHTML('afterbegin', `<span class="p-notes" title="${n} 条${NOUN}">${badgeHtml}</span>`);
        }
      } else if (badge && typeof badge.remove === 'function') {
        badge.remove();
      }
    }
    if (audioEnabled) syncAudioControlsInPlace();
    return true;
  }

  function transcriptsUrlForEntry(e) {
    const qs = [];
    if (DATA.package_id) qs.push(`package_id=${encodeURIComponent(DATA.package_id)}`);
    if (PAGE_SNAPSHOT_SHA) qs.push(`v=${encodeURIComponent(PAGE_SNAPSHOT_SHA)}`);
    const base = `/transcripts${qs.length ? '?' + qs.join('&') : ''}`;
    if (!e) return base;
    const h = [];
    if (e.source_id) h.push(`src=${encodeURIComponent(e.source_id)}`);
    const b = clipBounds(e);
    const tSec = b && Number.isFinite(b.coreStart)
      ? b.coreStart
      : (typeof e.startSeconds === 'number' && Number.isFinite(e.startSeconds) ? e.startSeconds : null);
    if (tSec !== null) h.push(`t=${encodeURIComponent(tSec.toFixed(2))}`);
    if (e.id) h.push(`entry=${encodeURIComponent(e.id)}`);
    return h.length ? `${base}#${h.join('&')}` : base;
  }

  function syncTranscriptsLinksInPlace() {
    const topLink = $('openTranscripts');
    if (topLink) {
      topLink.style.display = transcriptsEnabled ? '' : 'none';
      if (transcriptsEnabled) topLink.href = transcriptsUrlForEntry(null);
    }
    const dlTr = $('downloadTranscriptsLink');
    if (dlTr) {
      dlTr.style.display = transcriptsEnabled ? '' : 'none';
      if (transcriptsEnabled) {
        const trQs = [];
        if (DATA.package_id) trQs.push(`package_id=${encodeURIComponent(DATA.package_id)}`);
        if (PAGE_SNAPSHOT_SHA) trQs.push(`v=${encodeURIComponent(PAGE_SNAPSHOT_SHA)}`);
        dlTr.href = `/download/transcripts${trQs.length ? '?' + trQs.join('&') : ''}`;
        dlTr.download = `${safeFileStem(DATA.title)}_全部同期声.html`;
      }
    }
    if (typeof document !== 'undefined' && typeof document.querySelectorAll === 'function') {
      for (const foot of document.querySelectorAll('.orig-foot')) {
        if (foot && foot.style) foot.style.display = transcriptsEnabled ? '' : 'none';
      }
      if (transcriptsEnabled) {
        for (const a of document.querySelectorAll('.orig-all-link[data-entry]')) {
          const ent = E(a.dataset.entry);
          if (ent) a.href = transcriptsUrlForEntry(ent);
        }
      }
    }
  }

  function cardHTML(e) {
    const s = srcInfo(e);
    const n = notesOn(e.id).length;
    const fix = Array.isArray(e.corrections) ? e.corrections.length : 0;
    const flags = [
      e.changeTag ? `<span class="p-flag chg" title="${esc(e.changeTag)}">${esc(e.changeTag)}</span>` : '',
      fix ? `<span class="p-flag" title="${esc(e.corrections.join('\n'))}">已校字 ${fix}</span>` : '',
      e.audioCheck ? '<span class="p-flag warn">待核</span>' : '',
    ].join('');

    let detailParts = '';
    const playable = canPlayEntry(e);
    if (playable) {
      detailParts += playerHTML(e);
    }
    const origBtn = e.fullSourceText
      ? `<button type="button" class="d-orig-btn" data-orig="${esc(e.id)}">展开原始转录上下文</button>`
      : '';
    if (s || origBtn) {
      const fileTxt = s ? (s.origFile
        ? `<b>原文件</b><code>${esc(s.origFile)}</code><button type="button" class="d-copy" data-copy="${esc(s.origFile)}">复制</button>`
        : `<b>原文件</b><span>${esc(e.source || '')}</span>`) : '';
      detailParts += `<div class="d-meta-line"><span class="d-file">${fileTxt}</span>${origBtn}</div>`;
    }
    const noteRows = [];
    if (fix) noteRows.push(`<div class="d-row"><b>校字</b><span>${esc(e.corrections.join('；'))}</span></div>`);
    if (e.changeTag || e.changeNote) noteRows.push(`<div class="d-row"><b>本版改动</b><span>${esc(e.changeNote || e.changeTag)}</span></div>`);
    if (e.evidence) noteRows.push(`<div class="d-row"><b>依据</b><span>${esc(e.evidence)}</span></div>`);
    if (noteRows.length) detailParts += `<div class="d-notes">${noteRows.join('')}</div>`;
    if (e.fullSourceText) {
      const trFoot = `<div class="orig-foot" style="display:${transcriptsEnabled ? '' : 'none'}"><a class="orig-all-link" data-entry="${esc(e.id)}" href="${esc(transcriptsUrlForEntry(e))}" target="_blank" rel="noopener">没找到？在全部同期声中查看 ↗</a></div>`;
      detailParts += `<div class="orig" id="o-${esc(e.id)}">${String(e.fullSourceText).split('\n').map((l, i) => (
        `<span class="ln ${l.startsWith('▶') ? 'hit' : ''} ${playable ? 'playable' : ''}" data-line="${esc(e.id)}|${i}">${esc(l)}</span>`
      )).join('')}${trFoot}</div>`;
    }

    const cls = [
      'para',
      'entry-card',
      'k-' + (KCLS[e.type] || 'scene'),
      inSel(e.id) ? 'sel' : '',
      isSingle() && selA === e.id ? 'single' : '',
      n ? 'has-note' : '',
    ].filter(Boolean).join(' ');

    const avMode = normalizeAvMode(e.avMode || e.av_mode);
    const avMeta = avMode ? (AV_MODE_META[avMode] || { cls: 'av-other', label: avMode }) : null;
    const avBadge = avMeta ? `<span class="p-av ${avMeta.cls}" data-av="${esc(avMode)}">${esc(avMeta.label)}</span>` : '';

    return `<article class="${cls}" data-id="${esc(e.id)}"><span class="p-no" title="${esc(e.id)}">${NO(e.id)}</span>
      <div class="p-head"><span class="p-kind">${esc(KIND[e.type] || e.type)}</span>${avBadge}${e.source ? `<span class="p-src">${esc(e.source)}</span>` : ''}${e.stamp ? `<span class="p-tc">${esc(shortTc(e.stamp))}</span>` : ''}<span class="p-flags">${flags}</span><span class="p-right">${n ? `<span class="p-notes" title="${n} 条${NOUN}">${ICON_NOTE}${n}</span>` : ''}${typeof e.exactSeconds === 'number' && e.exactSeconds > 0 ? `<span class="p-dur">${e.exactSeconds.toFixed(1)}s</span>` : ''}</span></div>
      ${renderEntryBody(e)}${e.checkNote ? `<div class="check">${highlightText(e.checkNote)}</div>` : ''}
      ${detailParts ? `<div class="p-detail">${detailParts}</div>` : ''}
    </article>`;
  }

  function renderRhythmBar() {
    const bar = $('rhythmBar');
    if (!bar) return;
    const summary = computeAvModeSummary(entries, totalSeconds);
    if (!summary) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    const ledgerParts = [];
    if (totalSeconds > 0) ledgerParts.push(`Core ${mmss1(totalSeconds)}`);
    if (fullTimelineSeconds !== null) ledgerParts.push(`全线 ${mmss1(fullTimelineSeconds)}`);
    const ledgerHtml = ledgerParts.length ? `<span class="rhythm-ledger">${esc(ledgerParts.join(' · '))}</span>` : '';
    const resetHtml = avModeFilter
      ? `<button type="button" class="rhythm-reset" id="rhythmReset">显示全部</button>`
      : '';
    const trackHtml = summary.denomSeconds > 0
      ? `<div class="rhythm-track" aria-hidden="true">${summary.items.filter(it => it.pct > 0).map(it => (
          `<span class="rhythm-seg ${it.cls}" style="width:${it.pct.toFixed(1)}%" title="${esc(it.label)} ${it.pct.toFixed(1)}%"></span>`
        )).join('')}</div>`
      : '';
    const chipsHtml = summary.items.map(it => {
      const on = avModeFilter === it.mode;
      const metaParts = [`${it.count} 段`];
      if (it.seconds > 0) {
        metaParts.push(it.pct !== null ? `${mmss1(it.seconds)} (${it.pct.toFixed(1)}%)` : mmss1(it.seconds));
      }
      return `<button type="button" class="rhythm-chip${on ? ' on' : ''}" data-av-filter="${esc(it.mode)}" aria-pressed="${on ? 'true' : 'false'}"><span class="rhythm-dot ${it.cls}" aria-hidden="true"></span><span>${esc(it.label)}</span><span class="rc-meta">${esc(metaParts.join(' · '))}</span></button>`;
    }).join('');

    bar.hidden = false;
    bar.innerHTML = `<div class="rhythm-head"><span class="rhythm-title">声画节奏分布</span>${ledgerHtml}${resetHtml}</div>${trackHtml}<div class="rhythm-chips">${chipsHtml}</div>`;
  }

  function renderNav() {
    if ($('chapters')) {
      $('chapters').innerHTML = sections.map(s => {
        const n = comments.filter(x => {
          const ent = E(x.entryId);
          return ent && ent.chapter === s.id;
        }).length;
        const on = curCh === s.id;
        const subs = on && Array.isArray(s.subSections) && s.subSections.length
          ? `<div class="subs">${s.subSections.map(ss => `<button type="button" class="sub-link" data-sub="${esc(ss.id)}" title="${esc(ss.title)}">${esc(ss.title)}</button>`).join('')}</div>`
          : '';
        return `<button type="button" class="ch ${on ? 'on' : ''}" data-ch="${esc(s.id)}"><div class="ch-row"><span class="ch-no">${esc(s.id)}</span><span class="ch-name">${esc(chName(s.title))}</span><span class="ch-time">${mmss(s.exactSeconds)}</span></div>${n ? `<div class="ch-notes"><i></i>${n} 条${NOUN}</div>` : ''}</button>${subs}`;
      }).join('');
    }
    if ($('cntNote')) $('cntNote').textContent = String(entries.filter(e => notesOn(e.id).length).length);
    if ($('cntCheck')) $('cntCheck').textContent = String(entries.filter(e => e.audioCheck || (Array.isArray(e.corrections) && e.corrections.length)).length);
    const nSub = sections.reduce((a, s) => a + (Array.isArray(s.subSections) ? s.subSections.length : 0), 0);
    if ($('navFoot')) {
      $('navFoot').textContent = `${sections.length} 章${nSub ? ` · ${nSub} 小节` : ''} · ${entries.length} 段（同期声 ${entries.filter(e => e.type === '同期声').length}）`;
    }
  }

  function renderScript(scrollTop) {
    let html = '';
    let lastCh = '';
    let lastSub = '';
    let shown = 0;
    for (const e of entries) {
      if (!visible(e)) continue;
      shown += 1;
      if (e.chapter !== lastCh) {
        const s = sectionById[e.chapter];
        if (s) {
          html += `<div class="chapter ${lastCh ? '' : 'first'}" id="ch-${esc(s.id)}" data-chap="${esc(s.id)}"><h2>第${esc(chNum(s.id))}章 ${esc(chName(s.title))} <small>${mmss(s.exactSeconds)}</small></h2>${s.desc ? `<p class="ch-desc" title="点击展开 / 收起">${esc(s.desc)}</p>` : ''}</div>`;
        }
        lastCh = e.chapter;
        lastSub = '';
      }
      if (e.subId && e.subId !== lastSub) {
        const s = sectionById[e.chapter];
        const ss = s && Array.isArray(s.subSections) ? s.subSections.find(x => x.id === e.subId) : null;
        html += `<div class="sub" id="sub-${esc(e.subId)}"><span class="t">${esc(e.subTitle || e.subId)}</span><span class="line"></span>${ss ? `<span class="m">${ss.count} 段 · ${mmss(ss.exactSeconds)}</span>` : ''}</div>`;
        lastSub = e.subId;
      }
      html += cardHTML(e);
    }

    const qNorm = normQuery(query);
    if ($('qClear') && $('qClear').classList) $('qClear').classList.toggle('show', Boolean(query));
    if ($('qStat') && $('qStat').classList) {
      if (qNorm) {
        $('qStat').classList.add('show');
        if ($('qStatText')) $('qStatText').textContent = `匹配 ${shown} 段`;
      } else {
        $('qStat').classList.remove('show');
      }
    }

    if (!html) {
      const allCount = qNorm ? entries.filter(e => matchQuery(e, qNorm)).length : entries.length;
      if ((filter !== 'all' || avModeFilter) && allCount > 0) {
        const fn = [
          filter === 'note' ? `有${NOUN}` : (filter === 'check' ? '待核' : ''),
          avModeFilter || '',
        ].filter(Boolean).join(' / ');
        html = `<div class="no-result">「${esc(fn)}」下没有匹配段落（全部段落中有 ${allCount} 段匹配）<button type="button" id="switchAllBtn">切换到全部查看</button></div>`;
      } else {
        html = `<div class="no-result">没有找到匹配「${esc(qNorm)}」的段落</div>`;
      }
    }
    if ($('script')) $('script').innerHTML = html;
    if (scrollTop && $('main')) $('main').scrollTop = 0;
    if (player) syncPlayerUI();
  }

  function refreshCards(ids) {
    if (typeof document.querySelector !== 'function') {
      renderScript(false);
      return;
    }
    for (const id of ids) {
      const el = document.querySelector(`.entry-card[data-id="${id}"]`);
      if (!el) continue;
      const origEl = $('o-' + id);
      const wasOpen = origEl && origEl.classList && origEl.classList.contains('show');
      const e = E(id);
      if (!e) continue;
      el.outerHTML = cardHTML(e);
      if (wasOpen) {
        const nextOrig = $('o-' + id);
        if (nextOrig && nextOrig.classList) nextOrig.classList.add('show');
        const btn = document.querySelector(`[data-orig="${id}"]`);
        if (btn) btn.textContent = '收起原始转录上下文';
      }
      if (player && player.id === id) syncPlayerUI();
    }
  }

  /* ---------- Legacy Drafts (3-Path Safe Explicit Transition) ---------- */
  function newImportedDraftId() {
    return 'imp_' + Date.now().toString(36) + '_' + (++editGenCounter) + '_' + Math.random().toString(36).slice(2, 6);
  }

  function normalizeImportedLegacyDrafts(raw) {
    const out = {};
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
    for (const [k, dv] of Object.entries(raw)) {
      if (!dv || typeof dv !== 'object' || !String(dv.text || '').trim()) continue;
      const entryId = String(dv.entryId || k);
      const importId = String(dv.importId || k);
      const rec = {
        importId,
        entryId,
        text: String(dv.text),
        status: String(dv.status || ''),
        quote: String(dv.quote || ''),
      };
      if (dv.pendingCommentId) rec.pendingCommentId = String(dv.pendingCommentId);
      out[importId] = rec;
    }
    return out;
  }

  function readImportedLegacyDraftsFromStorage() {
    const store = getSafeLocalStorage();
    if (!store) return {};
    try {
      const imp = JSON.parse(store.getItem(IMPORTED_DRAFT_KEY) || '{}');
      return normalizeImportedLegacyDrafts(imp);
    } catch (_) {
      return {};
    }
  }

  function syncImportedLegacyDraftsFromStorage() {
    const stored = readImportedLegacyDraftsFromStorage();
    const merged = { ...stored };
    // Preserve any in-flight conversion owned by this tab
    for (const [impKey, dv] of Object.entries(importedLegacyDrafts || {})) {
      if (dv && isLegacyDraftConverting(impKey, 'imported', dv)) {
        merged[impKey] = dv;
      }
    }
    importedLegacyDrafts = merged;
    return importedLegacyDrafts;
  }

  function commitImportedLegacyDraftsStorage({ upsert = null, removeKeys = null } = {}) {
    const store = getSafeLocalStorage();
    const latest = store ? readImportedLegacyDraftsFromStorage() : { ...importedLegacyDrafts };
    if (upsert && typeof upsert === 'object') {
      for (const [k, v] of Object.entries(upsert)) {
        if (v && String(v.text || '').trim()) latest[k] = v;
      }
    }
    if (Array.isArray(removeKeys)) {
      for (const k of removeKeys) {
        delete latest[k];
      }
    }
    importedLegacyDrafts = latest;
    if (store) {
      try {
        store.setItem(IMPORTED_DRAFT_KEY, JSON.stringify(importedLegacyDrafts));
      } catch (_) {}
    }
    return importedLegacyDrafts;
  }

  function resolveImportedDraftKey(keyOrEntryId) {
    if (Object.prototype.hasOwnProperty.call(importedLegacyDrafts, keyOrEntryId)) {
      return keyOrEntryId;
    }
    let fallbackConverting = null;
    for (const [impKey, dv] of Object.entries(importedLegacyDrafts || {})) {
      if (!dv || !String(dv.text || '').trim()) continue;
      const eid = String(dv.entryId || impKey);
      if (eid === keyOrEntryId) {
        if (!isLegacyDraftConverting(impKey, 'imported', dv)) return impKey;
        if (!fallbackConverting) fallbackConverting = impKey;
      }
    }
    return fallbackConverting;
  }

  function getAllLegacyDrafts() {
    const list = [];
    for (const [ek, dv] of Object.entries(drafts || {})) {
      if (dv && String(dv.text || '').trim()) {
        list.push({ key: ek, entryId: ek, source: apiUrl ? 'server' : 'offline', draft: dv });
      }
    }
    for (const [impKey, dv] of Object.entries(importedLegacyDrafts || {})) {
      if (dv && String(dv.text || '').trim()) {
        list.push({ key: impKey, entryId: String(dv.entryId || impKey), source: 'imported', draft: dv });
      }
    }
    // Sort current selection first
    list.sort((a, b) => {
      const aCur = a.entryId === selA ? 0 : 1;
      const bCur = b.entryId === selA ? 0 : 1;
      return aCur - bCur || (IDX.get(a.entryId) ?? 99999) - (IDX.get(b.entryId) ?? 99999);
    });
    return list;
  }

  function isLegacyDraftConverting(draftKey, source, draftObj) {
    const key = `${source}:${draftKey}`;
    if (convertingLegacyKeys.has(key)) return true;
    if (source === 'imported') {
      const pid = draftObj && draftObj.pendingCommentId ? String(draftObj.pendingCommentId) : '';
      if (pid && (pendingImportedConverts.has(pid) || dirtyCommentUpserts.has(pid))) return true;
    } else if (source === 'server') {
      if (dirtyDraftConverts.has(draftKey)) return true;
    }
    return false;
  }

  function renderLegacyDraftBanner() {
    const banner = $('legacyDraftBanner');
    if (!banner) return;
    const list = getAllLegacyDrafts();
    if (!list.length) {
      banner.classList.remove('show');
      if ($('legacyDraftList')) $('legacyDraftList').innerHTML = '';
      return;
    }
    if ($('legacyDraftTitle')) {
      $('legacyDraftTitle').textContent = `检测到旧版未提交草稿（${list.length} 段）`;
    }
    if ($('legacyDraftList')) {
      $('legacyDraftList').innerHTML = list.map(item => {
        const label = IDX.has(item.entryId) ? rangeLabelFor(item.entryId, item.entryId) : item.entryId;
        const srcTag = item.source === 'imported' ? '导入旧草稿' : (item.source === 'server' ? '历史存档草稿' : '本地旧草稿');
        const busy = isLegacyDraftConverting(item.key, item.source, item.draft);
        return `<div class="legacy-item">
          <div class="legacy-item-head"><span>${esc(label)} · ${esc(srcTag)}</span></div>
          <div class="legacy-item-text">${esc(item.draft.text)}</div>
          <div class="legacy-item-actions">
            <button type="button" class="btn small primary" data-convert-draft="${esc(item.key)}" data-draft-source="${esc(item.source)}"${busy ? ' disabled' : ''}>${busy ? '转存中…' : `转为正式${NOUN}`}</button>
            <button type="button" class="btn small" data-discard-draft="${esc(item.key)}" data-draft-source="${esc(item.source)}"${busy ? ' disabled' : ''}>丢弃草稿</button>
          </div>
        </div>`;
      }).join('');
    }
    banner.classList.add('show');
  }

  function convertLegacyDraft(keyOrEntryId, source) {
    const ts = Date.now();
    const created = nowHm();

    if (source === 'imported') {
      const impKey = resolveImportedDraftKey(keyOrEntryId);
      if (!impKey) return;
      const dv = importedLegacyDrafts[impKey];
      if (!dv || !String(dv.text || '').trim()) return;
      if (isLegacyDraftConverting(impKey, 'imported', dv)) return;
      const rawEntryId = String(dv.entryId || impKey);
      const targetEntryId = IDX.has(rawEntryId) ? rawEntryId : (selA || (entries[0] ? entries[0].id : rawEntryId));
      const cid = dv.pendingCommentId || newCommentId();
      const commentObj = normalizeComment({
        id: cid,
        entryId: targetEntryId,
        endEntryId: targetEntryId,
        entryIds: [targetEntryId],
        rangeLabel: rangeLabelFor(targetEntryId, targetEntryId),
        quote: dv.quote || '',
        status: dv.status || '',
        text: String(dv.text),
        created,
        createdTs: ts,
        updatedTs: ts,
      });
      if (!NOTE(cid)) comments.push(commentObj);
      if (apiUrl) {
        dv.pendingCommentId = cid;
        convertingLegacyKeys.add('imported:' + impKey);
        dirtyCommentUpserts.set(cid, { op: { ...commentObj }, baseRev: 0, editGen: ++editGenCounter });
        pendingImportedConverts.set(cid, impKey);
        commitImportedLegacyDraftsStorage({ upsert: { [impKey]: dv } });
        persist(true);
      } else {
        commitImportedLegacyDraftsStorage({ removeKeys: [impKey] });
        persist(false);
      }
      renderNav();
      refreshCards([targetEntryId]);
      renderLegacyDraftBanner();
      renderAside(false);
      toast(`已将导入旧草稿转为正式${NOUN}`);
      return;
    }

    const entryId = keyOrEntryId;
    const targetEntryId = IDX.has(entryId) ? entryId : (selA || (entries[0] ? entries[0].id : entryId));
    const dv = drafts[entryId];
    if (!dv || !String(dv.text || '').trim()) return;
    if (isLegacyDraftConverting(entryId, source, dv)) return;
    const cid = newCommentId();
    const rLabel = rangeLabelFor(targetEntryId, targetEntryId);

    if (source === 'server' && apiUrl) {
      const baseRev = currentDraftServerRev(entryId);
      convertingLegacyKeys.add('server:' + entryId);
      dirtyDraftConverts.set(entryId, {
        op: {
          entryId,
          baseRev,
          commentId: cid,
          text: String(dv.text),
          quote: String(dv.quote || ''),
          status: String(dv.status || ''),
          created,
          createdTs: ts,
          endEntryId: targetEntryId,
          entryIds: [targetEntryId],
          rangeLabel: rLabel,
        },
        editGen: ++editGenCounter,
      });
      renderLegacyDraftBanner();
      persist(true);
      toast(`正在原子转为正式${NOUN}…`);
      return;
    }

    // Offline localStorage legacy draft conversion
    const commentObj = normalizeComment({
      id: cid,
      entryId: targetEntryId,
      endEntryId: targetEntryId,
      entryIds: [targetEntryId],
      rangeLabel: rLabel,
      quote: dv.quote || '',
      status: dv.status || '',
      text: String(dv.text),
      created,
      createdTs: ts,
      updatedTs: ts,
    });
    comments.push(commentObj);
    delete drafts[entryId];
    persist(false);
    renderNav();
    refreshCards([targetEntryId]);
    renderLegacyDraftBanner();
    renderAside(false);
    toast(`已转为正式${NOUN}`);
  }

  function discardLegacyDraft(keyOrEntryId, source) {
    if (source === 'imported') {
      const impKey = resolveImportedDraftKey(keyOrEntryId);
      if (!impKey) return;
      const dv = importedLegacyDrafts[impKey];
      if (dv && isLegacyDraftConverting(impKey, 'imported', dv)) return;
      convertingLegacyKeys.delete('imported:' + impKey);
      commitImportedLegacyDraftsStorage({ removeKeys: [impKey] });
      persistLocalOnly();
      renderLegacyDraftBanner();
      toast('已丢弃该条导入旧草稿');
      return;
    }
    const entryId = keyOrEntryId;
    const baseRev = currentDraftServerRev(entryId);
    convertingLegacyKeys.delete('server:' + entryId);
    delete drafts[entryId];
    dirtyDraftUpserts.delete(entryId);
    dirtyDraftConverts.delete(entryId);
    if (apiUrl) {
      dirtyDraftClears.set(entryId, { baseRev, editGen: ++editGenCounter });
      persist(true);
    } else {
      persistLocalOnly();
    }
    renderLegacyDraftBanner();
    toast('已丢弃旧版草稿');
  }

  /* ---------- Right Pane (Zero-Draft Inline Editing + Order B Local Preview Quote) ---------- */
  function clearOrderBPreview(removeDom = true) {
    pendingEditQuoteForId = '';
    pendingEditQuoteText = '';
    pendingEditQuoteRange = null;
    if (removeDom && $('asideBody') && typeof $('asideBody').querySelectorAll === 'function') {
      for (const el of $('asideBody').querySelectorAll('[data-preview-quote]')) {
        if (el && typeof el.remove === 'function') el.remove();
      }
    }
  }

  function clearOrderBTarget() {
    recentQuoteTargetId = '';
    recentQuoteTargetEntryId = '';
    clearOrderBPreview(true);
  }

  function isOrderBEligibleNote(cid, entryId) {
    if (!cid || !entryId) return false;
    if (cid !== recentQuoteTargetId || entryId !== recentQuoteTargetEntryId) return false;
    if (!isSingle() || selA !== entryId) return false;
    const n = NOTE(cid);
    if (!n) return false;
    const isMulti = (n.endEntryId && n.endEntryId !== n.entryId) || (Array.isArray(n.entryIds) && n.entryIds.length > 1);
    if (isMulti || n.entryId !== entryId) return false;
    if (String(n.quote || '').trim()) return false;
    return true;
  }

  function renderOrderBPreviewInPlace(cid, quoteText) {
    const box = $('asideBody');
    if (!box || typeof box.querySelectorAll !== 'function' || typeof box.querySelector !== 'function') return false;
    for (const el of box.querySelectorAll('[data-preview-quote]')) {
      if (el && typeof el.remove === 'function') el.remove();
    }
    if (!cid || !quoteText) return false;
    const cards = [...box.querySelectorAll('.note[data-note]')];
    const targetEl = cards.find(el => el.dataset && el.dataset.note === cid);
    if (!targetEl || typeof targetEl.insertAdjacentHTML !== 'function') return false;
    const html = `<div class="n-quote preview" data-preview-quote="${esc(cid)}"><span>${esc(quoteText)}</span><button type="button" data-preview-qx="${esc(cid)}" title="移除待附引用">×</button></div>`;
    const rangeChip = targetEl.querySelector('.n-range');
    if (rangeChip && typeof rangeChip.insertAdjacentHTML === 'function') {
      rangeChip.insertAdjacentHTML('afterend', html);
    } else {
      targetEl.insertAdjacentHTML('afterbegin', html);
    }
    return true;
  }

  function commitOrderBPreview(cid, explicitText, explicitRange, immediateServer = false) {
    const n = NOTE(cid);
    if (!n) {
      clearOrderBTarget();
      return false;
    }
    const qText = explicitText !== undefined
      ? String(explicitText || '')
      : (pendingEditQuoteForId === cid ? pendingEditQuoteText : '');
    const qRange = explicitRange !== undefined
      ? explicitRange
      : (pendingEditQuoteForId === cid ? pendingEditQuoteRange : null);
    if (!qText) return false;
    const baseRev = dirtyCommentUpserts.has(n.id) ? dirtyCommentUpserts.get(n.id).baseRev : currentCommentServerRev(n.id);
    n.quote = qText;
    const normQr = normalizeQuoteRange(qRange);
    if (normQr) n.quoteRange = normQr;
    else delete n.quoteRange;
    n.updated = nowHm();
    n.updatedTs = Date.now();
    dirtyCommentUpserts.set(n.id, { op: { ...n }, baseRev, editGen: ++editGenCounter });
    clearOrderBTarget();
    persist(immediateServer);
    return true;
  }

  function noteHTML(n, showRange) {
    const isMulti = (n.endEntryId && n.endEntryId !== n.entryId) || (Array.isArray(n.entryIds) && n.entryIds.length > 1);
    const chip = showRange && isMulti
      ? `<span class="n-range">${esc(n.rangeLabel || rangeLabelFor(n.entryId, n.endEntryId))}</span>`
      : '';
    let q = '';
    if (n.quote) {
      q = editingId === n.id
        ? `<div class="n-quote"><span>${esc(n.quote)}</span><button type="button" data-clear-quote="${esc(n.id)}" title="移除引用">×</button></div>`
        : `<div class="n-quote"><span>${esc(n.quote)}</span></div>`;
    } else if (pendingEditQuoteForId === n.id && pendingEditQuoteText) {
      q = `<div class="n-quote preview" data-preview-quote="${esc(n.id)}"><span>${esc(pendingEditQuoteText)}</span><button type="button" data-preview-qx="${esc(n.id)}" title="移除待附引用">×</button></div>`;
    }
    if (editingId === n.id) {
      return `<div class="note editing" data-note="${esc(n.id)}">${chip}${q}<textarea class="n-edit" data-edit="${esc(n.id)}" rows="1">${esc(n.text)}</textarea><div class="n-foot"><span>${esc(n.created)} · 边写边保存</span><button type="button" class="n-del" data-del="${esc(n.id)}">删除</button></div></div>`;
    }
    return `<div class="note" data-note="${esc(n.id)}">${chip}${q}<div class="n-text" data-open="${esc(n.id)}">${esc(n.text)}</div><div class="n-foot"><span>${esc(n.created)}</span><button type="button" class="n-del" data-del="${esc(n.id)}">删除</button></div></div>`;
  }

  function newNoteHTML() {
    const r = selRange();
    const cnt = r ? idsBetween(r[0], r[1]).length : 1;
    const ph = r && r[0] !== r[1]
      ? `给这 ${cnt} 段写一条${NOUN}…（边写边保存）`
      : `写一条新${NOUN}…（可语音输入，边写边保存）`;
    return `<div class="note new" id="newNote">${pendingQuote ? `<div class="n-quote"><span>${esc(pendingQuote)}</span><button type="button" id="qx" title="移除引用">×</button></div>` : ''}<textarea class="n-edit" id="newText" rows="2" placeholder="${ph}"></textarea></div>`;
  }

  function autosize(t) {
    if (!t || !t.style) return;
    t.style.height = 'auto';
    if (t.scrollHeight) t.style.height = t.scrollHeight + 'px';
  }

  function computeAsideData(r) {
    const single = r[0] === r[1];
    const e0 = E(r[0]);
    const e1 = E(r[1]);
    const s0 = e0 ? sectionById[e0.chapter] : null;
    let title = '';
    let sub = '';
    let list = [];
    if (single && e0) {
      const who = Array.isArray(e0.turns) && e0.turns.length
        ? [...new Set(e0.turns.map(t => t.speaker))].join('、')
        : (e0.person || '');
      title = `第 ${NO(e0.id)} 段 · ${KIND[e0.type] || e0.type}${who ? ' · ' + esc(who) : ''}`;
      sub = `${s0 ? `第${chNum(s0.id)}章` : ''}${e0.subTitle ? ' · ' + esc(e0.subTitle) : ''}${e0.stamp ? ' · ' + esc(shortTc(e0.stamp)) : ''}`;
      list = notesOn(e0.id);
    } else if (e0 && e1) {
      const ids = idsBetween(r[0], r[1]);
      const dur = ids.reduce((t, id) => t + (Number(E(id)?.exactSeconds) || 0), 0);
      title = `${rangeLabelFor(r[0], r[1])} · 共 ${ids.length} 段 · ${mmss1(dur)}`;
      sub = `${s0 ? `第${chNum(s0.id)}章` : ''}${e0.subTitle ? ' · ' + esc(e0.subTitle) : ''}${e1.subId && e1.subId !== e0.subId ? ' → ' + esc(e1.subTitle || e1.subId) : ''}`;
      list = comments.filter(n => n.entryId === r[0] && (n.endEntryId || n.entryId) === r[1]);
    }
    const shown = new Set(list.map(n => n.id));
    const others = comments
      .filter(n => {
        const ent = E(n.entryId);
        return ent && e0 && ent.chapter === e0.chapter && !shown.has(n.id);
      })
      .sort((x, y) => (IDX.get(x.entryId) ?? 0) - (IDX.get(y.entryId) ?? 0));
    const noteCntText = list.length ? `${list.length} 条 · 点文字可直接修改` : (single ? '' : '会同时标在这几段上');
    const othersHtml = others.length ? others.map(n => {
      const ent = E(n.entryId);
      const subHead = ent && ent.subTitle ? ent.subTitle.split(' ')[0] : '';
      return `<button type="button" class="other" data-go="${esc(n.id)}"><div class="o-where">${esc(n.rangeLabel || rangeLabelFor(n.entryId, n.endEntryId))}${subHead ? ' · ' + esc(subHead) : ''}</div><div class="o-text">${esc(n.text)}</div></button>`;
    }).join('') : `<div class="o-empty">本章其他段落还没有${NOUN}</div>`;
    return { single, s0, title, sub, list, others, noteCntText, othersHtml };
  }

  function syncAsideListsInPlace() {
    const box = $('asideBody');
    const r = selRange();
    if (!box || !r || typeof box.querySelector !== 'function') return false;
    const noteList = box.querySelector('#noteList');
    const otherList = box.querySelector('#otherNotesList');
    if (!noteList || !otherList) return false;
    const d = computeAsideData(r);
    noteList.innerHTML = d.list.map(n => noteHTML(n, d.single)).join('');
    const noteCnt = box.querySelector('#noteCnt');
    if (noteCnt) noteCnt.textContent = d.noteCntText;
    const otherCnt = box.querySelector('#otherNotesCnt');
    if (otherCnt) otherCnt.textContent = `${d.others.length} 条`;
    otherList.innerHTML = d.othersHtml;
    return true;
  }

  function renderAside(focusNew) {
    const box = $('asideBody');
    if (!box) return;
    const r = selRange();
    if (!r) {
      box.innerHTML = `<div class="empty-state"><b>点击中间任意段落开始${NOUN}</b>每段可写多条${NOUN}，边写边保存。<br>按住 <kbd>Shift</kbd> 点另一段可框选多段一起${NOUN}。<br>划选台词可直接在右侧引用${NOUN}，也可点击浮条「听选区」。<br>快捷键：<kbd>↑</kbd> <kbd>↓</kbd> 换段 · <kbd>空格</kbd> 播停 · <kbd>←</kbd> <kbd>→</kbd> 进退 2s</div>`;
      return;
    }
    const { single, s0, title, sub, list, others, noteCntText, othersHtml } = computeAsideData(r);

    box.innerHTML = `
      <div><div class="ctx-title">${title}</div><div class="ctx-sub">${sub}</div></div>
      <div>
        <div class="sec-h">${single ? `本段${NOUN}` : `这个范围的${NOUN}`} <span id="noteCnt">${noteCntText}</span></div>
        <div id="noteList">${list.map(n => noteHTML(n, single)).join('')}</div>
        ${newNoteHTML()}
      </div>
      <div>
        <div class="sec-h">${s0 ? `第${chNum(s0.id)}章的其他${NOUN}` : `本章其他${NOUN}`} <span id="otherNotesCnt">${others.length} 条</span></div>
        <div id="otherNotesList">${othersHtml}</div>
      </div>`;

    const ed = typeof box.querySelector === 'function' ? box.querySelector('.n-edit[data-edit]') : null;
    if (ed) {
      autosize(ed);
      if (typeof ed.focus === 'function') ed.focus();
      if (typeof ed.setSelectionRange === 'function') ed.setSelectionRange(ed.value.length, ed.value.length);
    } else if (focusNew && $('newText') && typeof $('newText').focus === 'function') {
      $('newText').focus();
    }
  }

  function syncSelectedCardsInPlace(a, b) {
    const nextB = b || a;
    const changed = selA !== a || selB !== nextB;
    selA = a;
    selB = nextB;
    liveSelRange = null;
    if (!selA || selA !== selB || (player && player.id !== selA)) stopPlayer();
    if (changed && typeof document.querySelectorAll === 'function') {
      const domCards = document.querySelectorAll('.entry-card[data-id]');
      const singleNow = isSingle();
      for (const el of domCards) {
        const id = el.dataset && el.dataset.id;
        if (!id || !el.classList) continue;
        el.classList.toggle('sel', inSel(id));
        el.classList.toggle('single', singleNow && selA === id);
      }
    }
    return changed;
  }

  function setSel(a, b, scrollTo) {
    const before = selRange() ? idsBetween(...selRange()) : [];
    selA = a;
    selB = b || a;
    editingId = null;
    pendingQuote = '';
    pendingQuoteRange = null;
    pendingQuoteSourceId = '';
    pendingQuoteSourceEndId = '';
    pendingQuoteAuto = false;
    clearOrderBTarget();
    selRangeAuto = false;
    skipNextCollapseQuoteClear = false;
    suppressAutoQuoteKey = '';
    liveSelRange = null;
    const after = selRange() ? idsBetween(...selRange()) : [];
    if (!a || a !== selB || (player && player.id !== a)) stopPlayer();
    if (pendingScriptRerender) {
      flushPendingScriptRerender();
    } else if (typeof document.querySelectorAll === 'function') {
      const domCards = document.querySelectorAll('.entry-card[data-id]');
      if (domCards && domCards.length) {
        const singleNow = isSingle();
        for (const el of domCards) {
          const id = el.dataset && el.dataset.id;
          if (!id || !el.classList) continue;
          el.classList.toggle('sel', inSel(id));
          el.classList.toggle('single', singleNow && selA === id);
        }
        if (audioEnabled) syncAudioControlsInPlace();
      } else {
        refreshCards([...new Set([...before, ...after])]);
      }
    } else {
      refreshCards([...new Set([...before, ...after])]);
    }
    if (scrollTo && typeof document.querySelector === 'function') {
      const el = document.querySelector(`.entry-card[data-id="${scrollTo}"]`);
      if (el && typeof el.scrollIntoView === 'function') {
        el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      }
    }
    renderConflictBanner();
    renderLegacyDraftBanner();
    renderAside(false);
  }

  /* ---------- Conflict Banner & Local Storage / Tab Recovery ---------- */
  function getActiveConflict() {
    if (!unresolvedConflicts.length) return null;
    const curKey = selA || '__unselected__';
    return unresolvedConflicts.find(c => c.entryId === curKey) || unresolvedConflicts[0];
  }
  function removeConflictByKey(key) {
    const idx = unresolvedConflicts.findIndex(c => c.key === key);
    if (idx >= 0) unresolvedConflicts.splice(idx, 1);
  }
  function removeConflictsMatching(predicate) {
    for (let i = unresolvedConflicts.length - 1; i >= 0; i -= 1) {
      if (predicate(unresolvedConflicts[i])) unresolvedConflicts.splice(i, 1);
    }
  }

  function renderConflictBanner() {
    const banner = $('conflictBanner');
    if (!banner || !banner.classList) return;
    const cf = getActiveConflict();
    if (!cf) {
      banner.classList.remove('show');
      return;
    }
    const moreTxt = unresolvedConflicts.length > 1 ? `（共 ${unresolvedConflicts.length} 项待处理冲突）` : '';
    const where = cf.entryId && IDX.has(cf.entryId) ? rangeLabelFor(cf.entryId, cf.entryId) : (cf.entryId || '当前段落');
    if (cf.kind === 'comment') {
      const srvTxt = cf.server_value && cf.server_value.text
        ? `服务端最新为「${cf.server_value.text.slice(0, 28)}」`
        : '服务端已更新';
      const locTxt = cf.localComment && cf.localComment.text
        ? `；本端修改为「${cf.localComment.text.slice(0, 28)}」`
        : '';
      if ($('conflictText')) {
        $('conflictText').textContent = `检测到另一端已先修改 ${where} 的${NOUN}（${srvTxt}${locTxt}）${moreTxt}。`;
      }
    } else {
      const srvTxt = cf.server_value && cf.server_value.text
        ? `服务端最新为「${cf.server_value.text.slice(0, 28)}」`
        : '服务端已被另一端清空或转存';
      const locTxt = cf.localDraft && cf.localDraft.text
        ? `；本端内容为「${cf.localDraft.text.slice(0, 28)}」`
        : '';
      if ($('conflictText')) {
        $('conflictText').textContent = `检测到另一端已先更新 ${where} 的旧草稿（${srvTxt}${locTxt}）${moreTxt}。`;
      }
    }
    banner.classList.add('show');
  }

  function serializePendingOps() {
    return {
      commentUpserts: [...dirtyCommentUpserts.entries()].map(([id, rec]) => ({ id, op: rec.op, baseRev: rec.baseRev })),
      commentDeletes: [...dirtyCommentDeletes],
      draftUpserts: [...dirtyDraftUpserts.entries()].map(([entryId, rec]) => ({
        entryId,
        text: rec.text,
        status: rec.status,
        quote: rec.quote,
        baseRev: rec.baseRev,
      })),
      draftClears: [...dirtyDraftClears.entries()].map(([entryId, rec]) => ({ entryId, baseRev: rec.baseRev })),
    };
  }

  function persistLocalOnly() {
    const store = getSafeLocalStorage();
    if (!store) return false;
    let ok = true;
    try {
      store.setItem(KEY, JSON.stringify(comments));
      store.setItem(DRAFT_KEY, JSON.stringify(drafts));
      store.setItem(DEL_KEY, JSON.stringify(deletedIds));
    } catch (_) {
      ok = false;
    }
    try {
      const pendingFlag = hasPendingOps();
      tabRecovery.writeBucket(
        store,
        RECOVERY_BUCKET_PREFIX,
        TAB_INSTANCE_ID,
        {
          conflicts: unresolvedConflicts,
          hasPending: pendingFlag,
          pending: pendingFlag ? serializePendingOps() : null,
        },
        Date.now()
      );
    } catch (_) {}
    return ok;
  }

  function loadLocal() {
    const store = getSafeLocalStorage();
    if (!store) return;
    try {
      const t = JSON.parse(store.getItem(KEY) || '[]');
      if (Array.isArray(t)) comments = t.map(normalizeComment).filter(Boolean);
    } catch (_) {}
    try {
      const d = JSON.parse(store.getItem(DRAFT_KEY) || '{}');
      if (d && typeof d === 'object' && !Array.isArray(d)) drafts = d;
    } catch (_) {}
    try {
      const imp = JSON.parse(store.getItem(IMPORTED_DRAFT_KEY) || '{}');
      if (imp && typeof imp === 'object' && !Array.isArray(imp)) {
        importedLegacyDrafts = normalizeImportedLegacyDrafts(imp);
      }
    } catch (_) {}
    try {
      const del = JSON.parse(store.getItem(DEL_KEY) || '[]');
      if (Array.isArray(del)) deletedIds = del;
    } catch (_) {}
    try {
      const recovered = tabRecovery.loadAndAdopt(store, RECOVERY_BUCKET_PREFIX, TAB_INSTANCE_ID, Date.now());
      unresolvedConflicts = recovered.conflicts;
      const pend = recovered.pending;
      let recoveredMutatedLocal = false;
      const deletedSet = new Set(deletedIds);
      for (const cid of pend.commentDeletes) {
        dirtyCommentDeletes.add(cid);
        if (!deletedSet.has(cid)) {
          deletedSet.add(cid);
          deletedIds.push(cid);
          recoveredMutatedLocal = true;
        }
      }
      if (deletedSet.size > 0) {
        const beforeLen = comments.length;
        comments = comments.filter(c => c && !deletedSet.has(c.id));
        if (comments.length !== beforeLen) recoveredMutatedLocal = true;
      }
      for (const item of pend.commentUpserts) {
        if (!item || !item.id || !item.op || deletedSet.has(item.id)) continue;
        const normOp = normalizeComment(item.op);
        if (!normOp) continue;
        dirtyCommentUpserts.set(item.id, {
          op: normOp,
          baseRev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
          editGen: ++editGenCounter,
        });
        const idx = comments.findIndex(c => c && c.id === item.id);
        if (idx >= 0) {
          comments[idx] = { ...comments[idx], ...normOp };
          recoveredMutatedLocal = true;
        } else {
          comments.push({ ...normOp });
          recoveredMutatedLocal = true;
        }
      }
      for (const item of pend.draftUpserts) {
        dirtyDraftUpserts.set(item.entryId, {
          text: String(item.text || ''),
          status: String(item.status || ''),
          quote: String(item.quote || ''),
          baseRev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
          editGen: ++editGenCounter,
        });
        if (item.text) {
          drafts[item.entryId] = {
            text: String(item.text),
            status: String(item.status || ''),
            quote: String(item.quote || ''),
            updatedTs: Date.now(),
          };
          recoveredMutatedLocal = true;
        }
      }
      for (const item of pend.draftClears) {
        dirtyDraftClears.set(item.entryId, {
          baseRev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
          editGen: ++editGenCounter,
        });
        if (!dirtyDraftUpserts.has(item.entryId) && Object.prototype.hasOwnProperty.call(drafts, item.entryId)) {
          delete drafts[item.entryId];
          recoveredMutatedLocal = true;
        }
      }
      if (recoveredMutatedLocal) {
        try {
          store.setItem(KEY, JSON.stringify(comments));
          store.setItem(DRAFT_KEY, JSON.stringify(drafts));
          store.setItem(DEL_KEY, JSON.stringify(deletedIds));
        } catch (_) {}
      }
    } catch (_) {}
    // Rebind any persisted imported legacy draft that already has an in-flight recovered comment upsert
    for (const [ek, dv] of Object.entries(importedLegacyDrafts || {})) {
      const pid = dv && dv.pendingCommentId ? String(dv.pendingCommentId) : '';
      if (!pid) continue;
      if (dirtyCommentUpserts.has(pid)) {
        pendingImportedConverts.set(pid, ek);
        convertingLegacyKeys.add('imported:' + ek);
      }
    }
  }

  /* ---------- Server Sync Engine ---------- */
  function projectStateFromRemote(remoteState) {
    if (!remoteState || remoteState.package_id !== DATA.package_id) return;
    refreshConflictsWithRemote(unresolvedConflicts, remoteState);

    const remoteDeleted = new Set(Array.isArray(remoteState.deletedIds) ? remoteState.deletedIds : []);
    for (const cid of dirtyCommentDeletes) remoteDeleted.add(cid);
    deletedIds = [...remoteDeleted];

    const commentMap = new Map();
    for (const c of (remoteState.comments || [])) {
      const nc = normalizeComment(c);
      if (nc && !remoteDeleted.has(nc.id)) commentMap.set(nc.id, nc);
    }
    for (const [cid, rec] of dirtyCommentUpserts.entries()) {
      if (!remoteDeleted.has(cid)) {
        const nc = normalizeComment(rec.op);
        if (nc) commentMap.set(cid, nc);
      }
    }
    comments = [...commentMap.values()].sort((a, b) => (a.createdTs || 0) - (b.createdTs || 0));

    const nextDrafts = { ...(remoteState.drafts || {}) };
    draftClearedRev = { ...(remoteState.draftClearedRev || {}) };
    for (const ek of dirtyDraftClears.keys()) delete nextDrafts[ek];
    for (const [ek, rec] of dirtyDraftUpserts.entries()) {
      nextDrafts[ek] = { text: rec.text, status: rec.status, quote: rec.quote, rev: rec.baseRev };
    }
    drafts = nextDrafts;

    // Merge latest cross-tab importedLegacyDrafts from localStorage (never clobber another tab's pending imports),
    // then clear only items whose pendingCommentId is already confirmed on the server.
    syncImportedLegacyDraftsFromStorage();
    const remoteCommentIdSet = new Set((remoteState.comments || []).filter(c => c && c.id).map(c => c.id));
    const confirmedImportedKeys = [];
    for (const [ek, dv] of Object.entries(importedLegacyDrafts || {})) {
      const pid = dv && dv.pendingCommentId ? String(dv.pendingCommentId) : '';
      if (pid && remoteCommentIdSet.has(pid) && !dirtyCommentUpserts.has(pid)) {
        pendingImportedConverts.delete(pid);
        convertingLegacyKeys.delete('imported:' + ek);
        confirmedImportedKeys.push(ek);
      }
    }
    if (confirmedImportedKeys.length) {
      commitImportedLegacyDraftsStorage({ removeKeys: confirmedImportedKeys });
    }

    if (recentQuoteTargetId) {
      const targetNote = NOTE(recentQuoteTargetId);
      if (!targetNote || String(targetNote.quote || '').trim()) {
        clearOrderBTarget();
      }
    }

    persistLocalOnly();
    updateHeaderSaveState();
    renderConflictBanner();
    renderLegacyDraftBanner();
    renderNav();
    if (!syncScriptBadgesInPlace()) renderScript(false);
    if (!editingId && !noteComposing) {
      const newTextEl = $('newText');
      const keepNewNoteAlive = Boolean(
        newTextEl
        && (
          (typeof document !== 'undefined' && document.activeElement === newTextEl)
          || String(newTextEl.value || '').length > 0
        )
      );
      if (!keepNewNoteAlive || !syncAsideListsInPlace()) {
        renderAside(false);
      }
    }
  }

  function applyAuthoritativeSnapshot(remoteState, reqSeq) {
    if (!remoteState || remoteState.package_id !== DATA.package_id) return false;
    const rev = Number.isInteger(remoteState.state_revision) ? remoteState.state_revision : 0;
    if (!orderTracker.shouldApplySnapshot(rev, reqSeq)) return false;
    lastRemoteSnapshot = remoteState;
    projectStateFromRemote(remoteState);
    return true;
  }

  function snapshotBatchOps() {
    const batch = {
      upsertComments: [],
      deleteCommentIds: [...dirtyCommentDeletes],
      upsertDrafts: [],
      clearDrafts: [],
      convertDrafts: [],
      meta: {
        commentUpsertGens: new Map(),
        draftUpsertGens: new Map(),
        draftClearGens: new Map(),
        draftConvertGens: new Map(),
        deletedIds: new Set(dirtyCommentDeletes),
      },
    };
    for (const [cid, rec] of dirtyCommentUpserts.entries()) {
      batch.upsertComments.push({ ...rec.op, baseRev: rec.baseRev });
      batch.meta.commentUpsertGens.set(cid, rec.editGen);
    }
    for (const [ek, rec] of dirtyDraftConverts.entries()) {
      batch.convertDrafts.push({ ...rec.op });
      batch.meta.draftConvertGens.set(ek, rec.editGen);
    }
    for (const [ek, rec] of dirtyDraftUpserts.entries()) {
      batch.upsertDrafts.push({
        entryId: ek,
        text: rec.text,
        status: rec.status,
        quote: rec.quote,
        baseRev: rec.baseRev,
      });
      batch.meta.draftUpsertGens.set(ek, rec.editGen);
    }
    for (const [ek, rec] of dirtyDraftClears.entries()) {
      batch.clearDrafts.push({ entryId: ek, baseRev: rec.baseRev });
      batch.meta.draftClearGens.set(ek, rec.editGen);
    }
    return batch;
  }

  function acknowledgeBatchOps(batch, conflicts, remoteState) {
    const hadConflicts = reconcileBatchAck({
      batch,
      conflicts: conflicts || [],
      remoteState: remoteState || null,
      currentAuthoritativeState: lastRemoteSnapshot || { comments, deletedIds, drafts, draftClearedRev },
      dirtyCommentUpserts,
      dirtyCommentDeletes,
      dirtyDraftUpserts,
      dirtyDraftClears,
      dirtyDraftConverts,
      unresolvedConflicts,
    });
    // Clear importedLegacyDrafts entries only after their upsertComment was server-confirmed without conflict
    const conflictedCommentIds = new Set(
      (conflicts || []).filter(c => c && c.kind === 'comment' && c.commentId).map(c => c.commentId)
    );
    const ackRemovedImportedKeys = [];
    for (const cid of batch.meta.commentUpsertGens.keys()) {
      if (pendingImportedConverts.has(cid)) {
        const origKey = pendingImportedConverts.get(cid);
        convertingLegacyKeys.delete('imported:' + origKey);
        if (!conflictedCommentIds.has(cid)) {
          pendingImportedConverts.delete(cid);
          const curDraft = importedLegacyDrafts[origKey];
          if (curDraft && curDraft.pendingCommentId === cid) {
            ackRemovedImportedKeys.push(origKey);
          }
        }
      }
    }
    if (ackRemovedImportedKeys.length) {
      commitImportedLegacyDraftsStorage({ removeKeys: ackRemovedImportedKeys });
    }
    for (const ek of batch.meta.draftConvertGens.keys()) {
      convertingLegacyKeys.delete('server:' + ek);
    }
    persistLocalOnly();
    renderConflictBanner();
    renderLegacyDraftBanner();
    return hadConflicts;
  }

  async function pullFromServerNow() {
    if (!apiUrl || typeof fetch !== 'function') return;
    const seq = ++reqSeqCounter;
    try {
      const res = await fetch(apiUrl, { cache: 'no-store' });
      if (res.status === 409) {
        markSnapshotStale();
        return;
      }
      if (res.status === 403) {
        serverOnline = false;
        updateHeaderSaveState();
        toast('访问令牌已失效，请从最新授权链接重新打开');
        return;
      }
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const remote = await res.json();
      serverOnline = true;
      applyAuthoritativeSnapshot(remote, seq);
      updateHeaderSaveState();
    } catch (_) {
      serverOnline = false;
      updateHeaderSaveState();
    }
  }

  async function pushToServerNow(useBeacon = false) {
    if (!apiUrl) return;
    if (!hasPendingOps()) return;

    if (useBeacon && typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
      const batch = snapshotBatchOps();
      const payloadStr = JSON.stringify({
        format: 'roughcut-annotated-review-live-state-v2',
        mode: MODE,
        package_id: DATA.package_id,
        draft_id: DATA.draft_id || null,
        title: DATA.title,
        version: DATA.version,
        base_revision: Math.max(0, orderTracker.getState().lastSyncedRevision),
        client_ops: {
          upsertComments: batch.upsertComments,
          deleteCommentIds: batch.deleteCommentIds,
          upsertDrafts: batch.upsertDrafts,
          clearDrafts: batch.clearDrafts,
          convertDrafts: batch.convertDrafts,
        },
      });
      try {
        navigator.sendBeacon(apiUrl, new Blob([payloadStr], { type: 'text/plain;charset=utf-8' }));
      } catch (_) {}
      return;
    }

    if (postInFlight) {
      postQueued = true;
      updateHeaderSaveState();
      return;
    }

    postInFlight = true;
    updateHeaderSaveState();
    const seq = ++reqSeqCounter;
    const batch = snapshotBatchOps();
    const payload = {
      format: 'roughcut-annotated-review-live-state-v2',
      mode: MODE,
      package_id: DATA.package_id,
      draft_id: DATA.draft_id || null,
      title: DATA.title,
      version: DATA.version,
      base_revision: Math.max(0, orderTracker.getState().lastSyncedRevision),
      client_ops: {
        upsertComments: batch.upsertComments,
        deleteCommentIds: batch.deleteCommentIds,
        upsertDrafts: batch.upsertDrafts,
        clearDrafts: batch.clearDrafts,
        convertDrafts: batch.convertDrafts,
      },
    };

    try {
      const res = await fetch(apiUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        keepalive: true,
      });
      if (res.status === 409) {
        serverOnline = false;
        markSnapshotStale();
        return;
      }
      if (res.status === 403) {
        serverOnline = false;
        updateHeaderSaveState();
        toast('访问令牌已失效，请从最新授权链接重新打开');
        return;
      }
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const body = await res.json();
      serverOnline = true;
      const hadConflicts = acknowledgeBatchOps(batch, body.conflicts || [], body.state || null);
      const applied = body.state ? applyAuthoritativeSnapshot(body.state, seq) : false;
      if (!applied && lastRemoteSnapshot) {
        projectStateFromRemote(lastRemoteSnapshot);
      }
      if (hadConflicts) {
        toast('存在并发冲突待处理，请在右侧顶部选择保留或采纳');
      }
    } catch (_) {
      serverOnline = false;
    } finally {
      postInFlight = false;
      updateHeaderSaveState();
      if (postQueued || (serverOnline && hasPendingOps())) {
        postQueued = false;
        setTimeout(() => pushToServerNow(false), 50);
      }
    }
  }

  function scheduleServerSync(delay = 350) {
    if (!apiUrl) return;
    clearTimeout(syncTimer);
    syncTimer = setTimeout(() => pushToServerNow(false), delay);
  }

  function persist(immediateServer = false) {
    persistLocalOnly();
    updateHeaderSaveState();
    if (apiUrl) {
      if (immediateServer) {
        clearTimeout(syncTimer);
        pushToServerNow(false);
      } else {
        scheduleServerSync(350);
      }
    }
  }

  function maybeShowIframeBanner() {
    if (typeof window === 'undefined' || window.self === window.top) return;
    let url = '';
    if (serverMode === 'lan' && DATA.lan_url) url = DATA.lan_url;
    else if (location.protocol === 'http:' || location.protocol === 'https:') url = location.href;
    else if (DATA.lan_url) url = DATA.lan_url;
    if (!url || !$('iframeBanner')) return;
    if ($('externalUrlText')) $('externalUrlText').textContent = url;
    if ($('openExternalUrl')) $('openExternalUrl').href = url;
    $('iframeBanner').classList.add('show');
    if ($('copyExternalUrl')) {
      $('copyExternalUrl').onclick = async () => {
        try {
          await navigator.clipboard.writeText(url);
          $('copyExternalUrl').textContent = '已复制';
        } catch (_) {
          toast('请手动复制地址到原生浏览器打开');
        }
      };
    }
  }

  async function detectAndSyncServerOnBoot() {
    if (typeof location === 'undefined' || (location.protocol !== 'http:' && location.protocol !== 'https:')) {
      apiUrl = '';
      serverMode = 'offline';
      audioEnabled = false;
      transcriptsEnabled = false;
      syncTranscriptsLinksInPlace();
      updateHeaderSaveState();
      maybeShowIframeBanner();
      return;
    }
    if (typeof fetch !== 'function') return;
    try {
      const hRes = await fetch('/api/health', { cache: 'no-store' });
      if (!hRes.ok) throw new Error('no health');
      const health = await hRes.json();
      if (!health || !health.ok) throw new Error('health not ok');
      if (
        (health.package_id && health.package_id !== DATA.package_id)
        || (PAGE_SNAPSHOT_SHA && health.snapshot_sha12 && health.snapshot_sha12 !== PAGE_SNAPSHOT_SHA)
      ) {
        markSnapshotStale();
        return;
      }
      apiUrl = '/api/state';
      serverMode = health.mode === 'lan' ? 'lan' : 'local';
      audioEnabled = Boolean(health.audio_enabled && PAGE_SNAPSHOT_SHA);
      transcriptsEnabled = Boolean(health.transcripts_enabled);
      syncTranscriptsLinksInPlace();
      const dl = $('downloadHtmlLink');
      if (dl) {
        dl.style.display = '';
        const dlQs = [];
        if (DATA.package_id) dlQs.push(`package_id=${encodeURIComponent(DATA.package_id)}`);
        if (PAGE_SNAPSHOT_SHA) dlQs.push(`v=${encodeURIComponent(PAGE_SNAPSHOT_SHA)}`);
        dl.href = `/download/html${dlQs.length ? '?' + dlQs.join('&') : ''}`;
        dl.download = DATA.download_filename || `${safeFileStem(DATA.title)}_台本.html`;
      }
      if (audioEnabled) {
        if (!syncAudioControlsInPlace() && isSingle()) refreshCards([selA]);
        if (fb && fb.classList && fb.classList.contains('show') && activeFloatSelection) {
          const e = E(activeFloatSelection.entryId);
          const canPlaySeg = Boolean(activeFloatSelection.sameCard && e && canPlayEntry(e) && activeFloatSelection.audioRange);
          if ($('fbPlay')) $('fbPlay').style.display = canPlaySeg ? '' : 'none';
          if ($('fbSep')) $('fbSep').style.display = canPlaySeg ? '' : 'none';
        }
      }
    } catch (_) {
      apiUrl = '';
      serverMode = 'offline';
      audioEnabled = false;
      transcriptsEnabled = false;
      syncTranscriptsLinksInPlace();
      updateHeaderSaveState();
      maybeShowIframeBanner();
      return;
    }

    maybeShowIframeBanner();

    const seq = ++reqSeqCounter;
    try {
      const res = await fetch(apiUrl, { cache: 'no-store' });
      if (res.status === 403) {
        serverOnline = false;
        updateHeaderSaveState();
        toast('访问令牌已失效，请从最新授权链接重新打开');
        return;
      }
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const remote = await res.json();
      if (!remote || remote.package_id !== DATA.package_id) {
        markSnapshotStale();
        return;
      }
      serverOnline = true;

      const remoteCommentsById = new Map((remote.comments || []).filter(c => c && c.id).map(c => [c.id, c]));
      const remoteDelSet = new Set(remote.deletedIds || []);
      refreshConflictsWithRemote(unresolvedConflicts, remote);

      for (const id of (deletedIds || [])) {
        if (!remoteDelSet.has(id)) dirtyCommentDeletes.add(id);
      }
      for (const c of (comments || [])) {
        if (c && c.id && !remoteDelSet.has(c.id) && !remoteCommentsById.has(c.id) && !dirtyCommentUpserts.has(c.id)) {
          dirtyCommentUpserts.set(c.id, { op: { ...c }, baseRev: 0, editGen: ++editGenCounter });
        }
      }

      applyAuthoritativeSnapshot(remote, seq);
      updateHeaderSaveState();
      if (hasPendingOps()) pushToServerNow(false);
    } catch (_) {
      serverOnline = false;
      updateHeaderSaveState();
    }
  }

  /* ---------- Toast ---------- */
  let toastTimer = null;
  function toast(msg, undo) {
    if (!$('toast') || !$('toastText')) return;
    $('toastText').textContent = msg;
    if ($('toastUndo')) $('toastUndo').hidden = !undo;
    $('toast').classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      if ($('toast') && $('toast').classList) $('toast').classList.remove('show');
    }, undo ? 4200 : 2400);
  }

  /* ---------- Export / Import ---------- */
  function sortedComments() {
    return [...comments].sort((x, y) => (
      (IDX.get(x.entryId) ?? 99999) - (IDX.get(y.entryId) ?? 99999)
      || (IDX.get(x.endEntryId || x.entryId) ?? 99999) - (IDX.get(y.endEntryId || y.entryId) ?? 99999)
      || (x.createdTs || 0) - (y.createdTs || 0)
    ));
  }

  function getReport() {
    return {
      format: 'roughcut-annotated-review-v1',
      mode: MODE,
      title: DATA.title,
      version: DATA.version,
      package_id: DATA.package_id,
      draft_id: DATA.draft_id || null,
      draft_schema_version: DATA.draft_schema_version || null,
      draft_content_hash: DATA.draft_content_hash || null,
      generated_at: new Date().toISOString(),
      comments: sortedComments().map(n => {
        const e = E(n.entryId) || {};
        const ch = sectionById[e.chapter];
        return {
          ...n,
          endEntryId: n.endEntryId || n.entryId,
          entryIds: Array.isArray(n.entryIds) && n.entryIds.length ? n.entryIds : [n.entryId],
          rangeLabel: n.rangeLabel || rangeLabelFor(n.entryId, n.endEntryId || n.entryId),
          chapter: ch ? ch.title : (e.chapter || null),
          subSection: e.subTitle || null,
          entryType: e.type || null,
          draftBlockId: e.draftBlockId || null,
          paragraph: e.paragraph || null,
          source: e.source || null,
          stamp: e.stamp || null,
          displayExcerpt: e.text || null,
          rawExcerpt: e.rawText || null,
        };
      }),
    };
  }

  function warnBeforeExport() {
    const cfCnt = unresolvedConflicts.length;
    const legacyCnt = getAllLegacyDrafts().length;
    if (cfCnt > 0 && typeof confirm === 'function') {
      if (!confirm(`检测到还有 ${cfCnt} 项未处理的编辑冲突（见右栏顶部提示条）。导出文件只包含当前已确认的${NOUN}。\n\n点击“确定”继续导出，点击“取消”先回去处理冲突。`)) {
        return false;
      }
    }
    if (legacyCnt > 0 && typeof confirm === 'function') {
      if (!confirm(`检测到还有 ${legacyCnt} 段未转存的旧版草稿。导出文件只包含正式${NOUN}。\n\n点击“确定”继续导出，点击“取消”先回去转存或丢弃。`)) {
        return false;
      }
    }
    return true;
  }

  function reportMd() {
    const titleNoun = IS_REF ? '定版对照笔记' : '台本批注';
    let out = `# ${DATA.title || '台本'} · ${titleNoun}\n\n绑定版本：${DATA.package_id}\n\n`;
    let lastCh = '';
    for (const n of sortedComments()) {
      const e0 = E(n.entryId);
      const s = e0 ? sectionById[e0.chapter] : null;
      if (s && s.id !== lastCh) {
        out += `## 第${chNum(s.id)}章 ${chName(s.title)}\n\n`;
        lastCh = s.id;
      }
      const endId = n.endEntryId || n.entryId;
      const rLabel = n.rangeLabel || rangeLabelFor(n.entryId, endId);
      out += `### ${rLabel}（${n.entryId}${endId !== n.entryId ? ' → ' + endId : ''}）\n`;
      const ids = Array.isArray(n.entryIds) && n.entryIds.length ? n.entryIds : idsBetween(n.entryId, endId);
      for (const id of ids) {
        const e = E(id);
        if (!e) continue;
        out += `> ${NO(id)}｜${KIND[e.type] || e.type}${e.source ? `｜${e.source} ${e.stamp || ''}` : ''}｜${String(e.text || '').replace(/\n/g, ' ')}\n`;
      }
      const statusPrefix = n.status ? `[${n.status}] ` : '';
      let quotePrefix = '';
      if (n.quote) {
        let locHint = '';
        const qr = normalizeQuoteRange(n.quoteRange);
        if (qr && ids.length === 1) {
          const ent0 = E(ids[0]);
          const bodyStr = ent0
            ? ((Array.isArray(ent0.turns) && ent0.turns.length) ? ent0.turns.map(t => t.text).join('\n') : String(ent0.text || ''))
            : '';
          if (bodyStr && bodyStr.indexOf(n.quote) !== bodyStr.lastIndexOf(n.quote)) {
            const occLabel = Number.isInteger(qr.occurrence) ? `第${qr.occurrence + 1}处，` : '';
            locHint = `（${occLabel}字位${qr.start}-${qr.end}）`;
          }
        }
        quotePrefix = `【引用${locHint}：${n.quote}】`;
      }
      out += `\n- ${statusPrefix}${quotePrefix}${n.text}\n\n`;
    }
    return out;
  }

  function scriptMd() {
    let out = `# ${DATA.title || '台本'}｜${DATA.version || ''}\n\n绑定版本：${DATA.package_id}\n精确总长：${mmss1(totalSeconds)}\n\n`;
    let lastCh = '';
    let lastSub = '';
    for (const e of entries) {
      const s = sectionById[e.chapter];
      if (e.chapter !== lastCh && s) {
        out += `\n## 第${chNum(s.id)}章 ${chName(s.title)}（${mmss(s.exactSeconds)}）\n`;
        lastCh = e.chapter;
        lastSub = '';
      }
      if (e.subId && e.subId !== lastSub) {
        out += `\n### ${e.subTitle || e.subId}\n\n`;
        lastSub = e.subId;
      }
      if ((e.type === '同期声' || e.type === '解说') && Array.isArray(e.turns) && e.turns.length) {
        out += `**${NO(e.id)}**　` + e.turns.map(t => `**${t.speaker}**　${t.text}`).join('\n') + '\n\n';
      } else {
        out += `**${NO(e.id)}**　［${KIND[e.type] || e.type}］${e.text}\n\n`;
      }
    }
    return out;
  }

  function downloadFile(name, text, type) {
    const blob = new Blob([text], { type });
    const u = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = u;
    a.download = name;
    if (document.body && typeof document.body.appendChild === 'function') document.body.appendChild(a);
    a.click();
    if (typeof a.remove === 'function') a.remove();
    setTimeout(() => URL.revokeObjectURL(u), 1000);
  }

  function importReviewJsonObject(o) {
    if (!o || typeof o !== 'object') throw new Error('无效的 JSON 对象');
    if (o.package_id !== DATA.package_id) throw new Error('文件绑定版本与当前台本不一致，拒绝跨版本导入');

    const incomingRaw = Array.isArray(o.comments)
      ? o.comments
      : (Array.isArray(o.notes)
          ? o.notes.map(x => ({
              id: x.id || newCommentId(),
              entryId: x.from_entry_id || x.entry_id || x.entryId,
              endEntryId: x.to_entry_id || x.endEntryId || x.from_entry_id || x.entry_id,
              entryIds: x.entryIds,
              rangeLabel: x.rangeLabel,
              quote: x.quote || '',
              status: x.status || '',
              text: x.text || '',
              created: x.time || x.created || nowHm(),
              createdTs: x.createdTs || Date.now(),
            }))
          : null);

    if (!incomingRaw) throw new Error('缺少 comments 数组');

    const valid = incomingRaw
      .filter(n => n && entById[n.entryId] && typeof n.text === 'string' && n.text.trim())
      .map(n => normalizeComment({
        id: n.id || newCommentId(),
        entryId: n.entryId,
        endEntryId: n.endEntryId && entById[n.endEntryId] ? n.endEntryId : n.entryId,
        entryIds: Array.isArray(n.entryIds) ? n.entryIds.filter(id => !!entById[id]) : undefined,
        rangeLabel: n.rangeLabel || '',
        status: n.status || '',
        quote: n.quote || '',
        quoteRange: n.quoteRange,
        text: n.text,
        created: n.created || nowHm(),
        createdTs: n.createdTs || Date.now(),
        updatedTs: n.updatedTs || Date.now(),
      }))
      .filter(Boolean);

    const legacyDraftMap = {};
    if (o.drafts && typeof o.drafts === 'object' && !Array.isArray(o.drafts)) {
      for (const [ek, dv] of Object.entries(o.drafts)) {
        if (dv && typeof dv === 'object' && String(dv.text || '').trim()) {
          legacyDraftMap[ek] = {
            text: String(dv.text),
            status: String(dv.status || ''),
            quote: String(dv.quote || ''),
          };
        }
      }
    }
    const legacyCount = Object.keys(legacyDraftMap).length;

    if (typeof confirm === 'function') {
      const extraDraftNote = legacyCount ? `，以及 ${legacyCount} 段旧版未提交草稿` : '';
      if (!confirm(`检测到 ${valid.length} 条有效${NOUN}${extraDraftNote}。导入将合并到现有记录中，确定？`)) return;
    }

    const existingIds = new Set(comments.map(x => x.id));
    const deletedSet = new Set(deletedIds);
    for (const item of valid) {
      let toInsert = item;
      if (deletedSet.has(toInsert.id)) {
        // Never collide with server delete tombstones: assign fresh unique ID on re-import
        toInsert = { ...toInsert, id: newCommentId() };
      }
      if (!existingIds.has(toInsert.id)) {
        existingIds.add(toInsert.id);
        comments.push(toInsert);
        dirtyCommentUpserts.set(toInsert.id, { op: { ...toInsert }, baseRev: 0, editGen: ++editGenCounter });
      }
    }

    if (legacyCount > 0) {
      if (apiUrl) {
        // Online mode: read-modify-write IMPORTED_DRAFT_KEY with unique importId so concurrent imports & other tabs never overwrite
        syncImportedLegacyDraftsFromStorage();
        const toUpsert = {};
        for (const [ek, dv] of Object.entries(legacyDraftMap)) {
          const duplicateIdle = Object.entries(importedLegacyDrafts).some(([impKey, cur]) => (
            cur
            && String(cur.entryId || impKey) === ek
            && String(cur.text || '') === String(dv.text || '')
            && String(cur.status || '') === String(dv.status || '')
            && String(cur.quote || '') === String(dv.quote || '')
            && !isLegacyDraftConverting(impKey, 'imported', cur)
          ));
          if (!duplicateIdle) {
            const impKey = newImportedDraftId();
            toUpsert[impKey] = {
              importId: impKey,
              entryId: ek,
              text: String(dv.text),
              status: String(dv.status || ''),
              quote: String(dv.quote || ''),
            };
          }
        }
        if (Object.keys(toUpsert).length) {
          commitImportedLegacyDraftsStorage({ upsert: toUpsert });
        }
      } else {
        Object.assign(drafts, legacyDraftMap);
      }
    }

    persist(true);
    renderNav();
    renderScript(false);
    renderLegacyDraftBanner();
    renderAside(false);
    toast(`已导入 ${valid.length} 条${NOUN}${legacyCount ? `（另含 ${legacyCount} 段旧草稿待确认）` : ''}`);
  }

  /* ---------- Event Wiring ---------- */
  const stem = safeFileStem(DATA.title);
  const exportNoun = IS_REF ? '定版笔记' : '台本批注';

  if ($('menuBtn') && $('menu')) {
    $('menuBtn').addEventListener('click', ev => {
      if (ev && ev.stopPropagation) ev.stopPropagation();
      $('menu').classList.toggle('open');
    });
  }
  if (typeof document.addEventListener === 'function') {
    document.addEventListener('click', ev => {
      if ($('menu') && ev && ev.target && typeof ev.target.closest === 'function' && !ev.target.closest('#menu')) {
        $('menu').classList.remove('open');
      }
    });
  }

  if ($('copyMd')) {
    $('copyMd').addEventListener('click', async () => {
      if ($('menu') && $('menu').classList) $('menu').classList.remove('open');
      if (!warnBeforeExport()) return;
      const txt = reportMd();
      try {
        await navigator.clipboard.writeText(txt);
        toast(`已复制全部 ${comments.length} 条${NOUN}（Markdown）`);
      } catch (_) {
        const ta = document.createElement('textarea');
        ta.value = txt;
        if (document.body && document.body.appendChild) document.body.appendChild(ta);
        if (ta.select) ta.select();
        try {
          if (document.execCommand) document.execCommand('copy');
          toast(`已复制全部 ${comments.length} 条${NOUN}`);
        } catch (_) {
          toast('剪贴板受限，请改用「导出」菜单');
        }
        if (ta.remove) ta.remove();
      }
    });
  }
  if ($('exportMd')) {
    $('exportMd').addEventListener('click', () => {
      if ($('menu') && $('menu').classList) $('menu').classList.remove('open');
      if (!warnBeforeExport()) return;
      downloadFile(`${stem}_${exportNoun}.md`, reportMd(), 'text/markdown;charset=utf-8');
    });
  }
  if ($('exportJson')) {
    $('exportJson').addEventListener('click', () => {
      if ($('menu') && $('menu').classList) $('menu').classList.remove('open');
      if (!warnBeforeExport()) return;
      downloadFile(`${stem}_${exportNoun}.json`, JSON.stringify(getReport(), null, 2), 'application/json;charset=utf-8');
    });
  }
  if ($('downloadDraft')) {
    $('downloadDraft').addEventListener('click', () => {
      if ($('menu') && $('menu').classList) $('menu').classList.remove('open');
      downloadFile(`${stem}_完整文字稿.md`, scriptMd(), 'text/markdown;charset=utf-8');
    });
  }
  if ($('importBtn') && $('fileImport')) {
    $('importBtn').addEventListener('click', () => {
      if ($('menu') && $('menu').classList) $('menu').classList.remove('open');
      $('fileImport').click();
    });
  }
  if ($('fileImport')) {
    $('fileImport').addEventListener('change', async ev => {
      const f = ev && ev.target && ev.target.files ? ev.target.files[0] : null;
      if (!f) return;
      try {
        const parsed = JSON.parse(await f.text());
        importReviewJsonObject(parsed);
      } catch (err) {
        toast('导入失败：' + (err && err.message ? err.message : '无效 JSON'));
      }
      if (ev && ev.target) ev.target.value = '';
    });
  }

  // Conflict banner buttons
  if ($('conflictKeepLocal')) {
    $('conflictKeepLocal').addEventListener('click', () => {
      const cf = getActiveConflict();
      if (!cf) return;
      removeConflictByKey(cf.key);
      renderConflictBanner();
      if (cf.kind === 'comment' && cf.commentId && cf.localComment) {
        const localObj = normalizeComment(cf.localComment);
        if (localObj) {
          const idx = comments.findIndex(x => x.id === cf.commentId);
          if (idx >= 0) comments[idx] = localObj;
          else comments.push(localObj);
          dirtyCommentUpserts.set(cf.commentId, {
            op: { ...localObj },
            baseRev: cf.server_rev,
            editGen: ++editGenCounter,
          });
        }
        persist(true);
        renderNav();
        renderScript(false);
        renderAside(false);
        return;
      }
      // Draft conflict (legacy or recovered): resolve directly into formal comment or clear
      if (cf.action === 'clear' || !cf.localDraft || !String(cf.localDraft.text || '').trim()) {
        delete drafts[cf.entryId];
        dirtyDraftUpserts.delete(cf.entryId);
        dirtyDraftClears.set(cf.entryId, { baseRev: cf.server_rev, editGen: ++editGenCounter });
      } else {
        const targetId = IDX.has(cf.entryId) ? cf.entryId : (selA || (entries[0] ? entries[0].id : cf.entryId));
        const cid = newCommentId();
        const ts = Date.now();
        const formal = normalizeComment({
          id: cid,
          entryId: targetId,
          endEntryId: targetId,
          entryIds: [targetId],
          rangeLabel: rangeLabelFor(targetId, targetId),
          quote: cf.localDraft.quote || '',
          status: cf.localDraft.status || '',
          text: String(cf.localDraft.text),
          created: nowHm(),
          createdTs: ts,
          updatedTs: ts,
        });
        if (formal) {
          comments.push(formal);
          dirtyCommentUpserts.set(cid, { op: { ...formal }, baseRev: 0, editGen: ++editGenCounter });
        }
      }
      persist(true);
      renderNav();
      renderScript(false);
      renderLegacyDraftBanner();
      renderAside(false);
    });
  }

  if ($('conflictAcceptServer')) {
    $('conflictAcceptServer').addEventListener('click', () => {
      const cf = getActiveConflict();
      if (!cf) return;
      removeConflictByKey(cf.key);
      renderConflictBanner();
      if (cf.kind === 'comment' && cf.commentId) {
        dirtyCommentUpserts.delete(cf.commentId);
        if (deletedIds.includes(cf.commentId)) {
          comments = comments.filter(x => x.id !== cf.commentId);
        } else {
          const idx = comments.findIndex(x => x.id === cf.commentId);
          const existing = idx >= 0 ? comments[idx] : null;
          const existingRev = existing && Number.isInteger(existing.rev) ? existing.rev : 0;
          const cfRev = cf.server_value && Number.isInteger(cf.server_value.rev) ? cf.server_value.rev : (cf.server_rev || 0);
          if (cf.server_value && (!existing || cfRev >= existingRev)) {
            const normSrv = normalizeComment(cf.server_value);
            if (normSrv) {
              if (idx >= 0) comments[idx] = normSrv;
              else comments.push(normSrv);
            }
          }
        }
        if (editingId === cf.commentId) editingId = null;
      } else {
        dirtyDraftUpserts.delete(cf.entryId);
        dirtyDraftClears.delete(cf.entryId);
        dirtyDraftConverts.delete(cf.entryId);
        const curRev = currentDraftServerRev(cf.entryId);
        const cfRev = Number.isInteger(cf.server_rev) ? cf.server_rev : 0;
        if (cfRev >= curRev) {
          if (cf.server_value && cf.server_value.text) drafts[cf.entryId] = { ...cf.server_value };
          else delete drafts[cf.entryId];
        }
      }
      persistLocalOnly();
      updateHeaderSaveState();
      renderNav();
      renderScript(false);
      renderLegacyDraftBanner();
      renderAside(false);
    });
  }

  // Legacy draft banner clicks
  if ($('legacyDraftBanner')) {
    $('legacyDraftBanner').addEventListener('click', ev => {
      const t = ev && ev.target;
      if (!t || typeof t.closest !== 'function') return;
      const conv = t.closest('[data-convert-draft]');
      if (conv) {
        convertLegacyDraft(conv.dataset.convertDraft, conv.dataset.draftSource || 'offline');
        return;
      }
      const disc = t.closest('[data-discard-draft]');
      if (disc) {
        discardLegacyDraft(disc.dataset.discardDraft, disc.dataset.draftSource || 'offline');
      }
    });
  }

  // Left sidebar nav, filter, and IME-safe search
  if ($('chapters')) {
    $('chapters').addEventListener('click', ev => {
      const t = ev && ev.target;
      if (!t || typeof t.closest !== 'function') return;
      const sb = t.closest('[data-sub]');
      if (sb) {
        const target = $('sub-' + sb.dataset.sub);
        if (target && target.scrollIntoView) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
        return;
      }
      const b = t.closest('[data-ch]');
      if (!b) return;
      curCh = b.dataset.ch;
      renderNav();
      const chEl = $('ch-' + b.dataset.ch);
      if (chEl && chEl.scrollIntoView) chEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  }
  if ($('seg')) {
    $('seg').addEventListener('click', ev => {
      const b = ev && ev.target && typeof ev.target.closest === 'function' ? ev.target.closest('[data-f]') : null;
      if (!b) return;
      filter = b.dataset.f;
      if ($('seg').children) {
        for (const x of [...$('seg').children]) {
          if (x.classList) x.classList.toggle('on', x === b);
        }
      }
      renderScript(true);
    });
  }
  function applySearch() {
    const next = $('q') ? $('q').value : '';
    if (next === query) return;
    query = next;
    renderScript(true);
  }
  function clearSearch() {
    if ($('q')) $('q').value = '';
    qComposing = false;
    applySearch();
  }
  if ($('q')) {
    $('q').addEventListener('compositionstart', () => { qComposing = true; });
    $('q').addEventListener('compositionend', () => { qComposing = false; applySearch(); });
    $('q').addEventListener('input', () => { if (!qComposing) applySearch(); });
    $('q').addEventListener('change', () => { qComposing = false; applySearch(); });
    $('q').addEventListener('keydown', ev => {
      if (ev.key === 'Enter') { qComposing = false; applySearch(); }
      if (ev.key === 'Escape') { clearSearch(); if ($('q').blur) $('q').blur(); }
    });
  }
  if ($('qClear')) $('qClear').addEventListener('click', clearSearch);
  if ($('qReset')) {
    $('qReset').addEventListener('click', () => {
      filter = 'all';
      avModeFilter = '';
      if ($('seg') && $('seg').children) {
        for (const x of [...$('seg').children]) {
          if (x.classList) x.classList.toggle('on', x.dataset && x.dataset.f === 'all');
        }
      }
      renderRhythmBar();
      clearSearch();
    });
  }
  if ($('rhythmBar')) {
    $('rhythmBar').addEventListener('click', ev => {
      const t = ev && ev.target;
      if (!t || typeof t.closest !== 'function') return;
      if (t.id === 'rhythmReset' || t.closest('#rhythmReset')) {
        avModeFilter = '';
        renderRhythmBar();
        renderScript(true);
        return;
      }
      const chip = t.closest('[data-av-filter]');
      if (!chip || !chip.dataset) return;
      const picked = chip.dataset.avFilter || '';
      avModeFilter = avModeFilter === picked ? '' : picked;
      renderRhythmBar();
      renderScript(true);
    });
  }

  // Audio progress bar scrubbing
  let scrubbing = null;
  function scrubAt(trackEl, clientX, autoPlay) {
    if (!trackEl || typeof trackEl.getBoundingClientRect !== 'function') return;
    const rect = trackEl.getBoundingClientRect();
    const ratio = (clientX - rect.left) / Math.max(1, rect.width);
    seekByRatio(trackEl.dataset.track, ratio, autoPlay);
  }
  if ($('script')) {
    $('script').addEventListener('pointerdown', ev => {
      const tr = ev && ev.target && typeof ev.target.closest === 'function' ? ev.target.closest('.pl-track') : null;
      if (!tr) return;
      if (ev.preventDefault) ev.preventDefault();
      scrubbing = tr;
      tr.classList.add('scrubbing');
      if (tr.setPointerCapture) try { tr.setPointerCapture(ev.pointerId); } catch (_) {}
      scrubAt(tr, ev.clientX, true);
    });
    $('script').addEventListener('mousedown', ev => {
      const t = ev && ev.target;
      if (!t || typeof t.closest !== 'function') return;
      if (ev.shiftKey && t.closest('.entry-card')) {
        if (ev.preventDefault) ev.preventDefault();
        return;
      }
      const tog = t.closest('[data-toggle]');
      if (tog) {
        if (ev.preventDefault) ev.preventDefault();
        const sel = typeof getSelection === 'function' ? getSelection() : null;
        const resolved = resolveSelectionAudioRange(sel, entById);
        if (resolved && resolved.sameCard && resolved.entryId === tog.dataset.toggle && resolved.audioRange) {
          liveSelRange = resolved;
        } else {
          liveSelRange = null;
        }
      }
    });
    $('script').addEventListener('click', ev => {
      const t = ev && ev.target;
      if (!t) return;
      if (t.id === 'switchAllBtn') {
        filter = 'all';
        avModeFilter = '';
        if ($('seg') && $('seg').children) {
          for (const x of [...$('seg').children]) {
            if (x.classList) x.classList.toggle('on', x.dataset && x.dataset.f === 'all');
          }
        }
        renderRhythmBar();
        renderScript(true);
        return;
      }
      if (typeof t.closest === 'function') {
        if (t.closest('.pl-track')) return;
        const pad = t.closest('[data-togglepad]');
        if (pad) { togglePadMode(pad.dataset.togglepad); return; }
        const clr = t.closest('[data-clearsub]');
        if (clr) { resetSubRange(clr.dataset.clearsub); return; }
        const tog = t.closest('[data-toggle]');
        if (tog) { togglePlay(tog.dataset.toggle); return; }
        const ln = t.closest('[data-line]');
        if (ln) {
          const [id, i] = ln.dataset.line.split('|');
          const e = E(id);
          if (e && canPlayEntry(e) && e.fullSourceText) {
            const line = String(e.fullSourceText).split('\n')[+i] || '';
            const m = line.match(/\|\s*([\d:.]+)[–—-]([\d:.]+)\s*\|/);
            if (m) playSegment(id, toSec(m[1]), toSec(m[2]), '单句');
          }
          return;
        }
      }
      if (t.dataset && t.dataset.orig) {
        const box = $('o-' + t.dataset.orig);
        if (box && box.classList) {
          const show = box.classList.toggle('show');
          t.textContent = show ? '收起原始转录上下文' : '展开原始转录上下文';
        }
        return;
      }
      if (t.dataset && t.dataset.copy) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(t.dataset.copy).catch(() => {});
        }
        toast('已复制文件名');
        return;
      }
      if (t.classList && t.classList.contains('ch-desc')) {
        t.classList.toggle('open');
        return;
      }
      const card = typeof t.closest === 'function' ? t.closest('.entry-card') : null;
      if (!card || !card.dataset || !card.dataset.id) return;
      const id = card.dataset.id;
      if (ev.shiftKey && selA) {
        const s = typeof getSelection === 'function' ? getSelection() : null;
        if (s && s.removeAllRanges) s.removeAllRanges();
        setSel(selA, id);
        return;
      }
      const selStr = typeof getSelection === 'function' ? String(getSelection() || '').trim() : '';
      if (selStr) return;
      if (!(isSingle() && selA === id)) setSel(id, id);
    });
  }

  if (typeof document.addEventListener === 'function') {
    document.addEventListener('pointermove', ev => {
      if (!scrubbing) return;
      scrubAt(scrubbing, ev.clientX, false);
    });
    document.addEventListener('pointerup', () => {
      if (!scrubbing) return;
      scrubbing.classList.remove('scrubbing');
      scrubbing = null;
    });
  }

  // Text selection floating bar + direct right-panel quote sync
  const fb = $('floatBar');
  let activeFloatSelection = null;
  let selChangeTimer = null;

  function selectionSignature(info) {
    if (!info || !info.entryId) return '';
    const qr = info.quoteRange ? `|${info.quoteRange.start}:${info.quoteRange.end}` : '';
    return `${info.entryId}|${info.endEntryId || info.entryId}|${info.text || ''}${qr}`;
  }

  function positionFloatBar(range) {
    if (!fb || !range) return;
    let r = null;
    if (typeof range.getClientRects === 'function') {
      const rects = [...range.getClientRects()].filter(x => x && (x.width > 0 || x.height > 0));
      if (rects.length) r = rects[rects.length - 1];
    }
    if (!r && typeof range.getBoundingClientRect === 'function') {
      r = range.getBoundingClientRect();
    }
    if (!r) return;
    const winW = typeof innerWidth === 'number' ? innerWidth : 1024;
    const winH = typeof innerHeight === 'number' ? innerHeight : 800;
    const rectBottom = typeof r.bottom === 'number' ? r.bottom : (r.top + (r.height || 0));
    const barW = fb.offsetWidth || 168;
    const barH = fb.offsetHeight || 30;
    const preferBelow = rectBottom + barH + 14 <= winH;
    const topPx = preferBelow ? (rectBottom + 8) : Math.max(60, r.top - barH - 8);
    fb.style.left = Math.max(12, Math.min(winW - barW - 12, r.left + (r.width || 0) / 2 - barW / 2)) + 'px';
    fb.style.top = Math.max(60, topPx) + 'px';
  }

  function clearAutoPendingQuoteIfIdle() {
    if (pendingEditQuoteForId) {
      clearOrderBPreview(true);
    }
    if (!pendingQuoteAuto) return;
    const nt = $('newText');
    const activeNew = Boolean(
      nt
      && (
        (typeof document !== 'undefined' && document.activeElement === nt)
        || String(nt.value || '').trim().length > 0
      )
    );
    if (editingId || noteComposing || activeNew) return;
    pendingQuote = '';
    pendingQuoteRange = null;
    pendingQuoteSourceId = '';
    pendingQuoteSourceEndId = '';
    pendingQuoteAuto = false;
    renderAside(false);
  }

  function handleSelectionChange(evTarget) {
    if (!fb) return;
    const sel = typeof getSelection === 'function' ? getSelection() : null;
    const resolved = resolveSelectionAudioRange(sel, entById);
    if (!resolved || !resolved.entryId) {
      fb.classList.remove('show');
      activeFloatSelection = null;
      suppressAutoQuoteKey = '';
      const inAside = Boolean(
        lastPointerDownInAside
        || (evTarget && typeof evTarget.closest === 'function' && evTarget.closest('#aside'))
        || (
          typeof document !== 'undefined'
          && document.activeElement
          && typeof document.activeElement.closest === 'function'
          && document.activeElement.closest('#aside')
        )
      );
      if (skipNextCollapseQuoteClear) {
        skipNextCollapseQuoteClear = false;
      } else if (!inAside) {
        clearAutoPendingQuoteIfIdle();
      }
      flushPendingScriptRerender();
      return;
    }

    skipNextCollapseQuoteClear = false;
    const sig = selectionSignature(resolved);
    if (suppressAutoQuoteKey && suppressAutoQuoteKey !== sig) {
      suppressAutoQuoteKey = '';
    }

    const nt = $('newText');
    const hasTypedNew = Boolean(nt && String(nt.value || '').trim().length > 0);
    const nextQuote = resolved.text;
    const nextRange = resolved.sameCard ? normalizeQuoteRange(resolved.quoteRange) : null;

    // Order B (paste-first -> drag script): pure local transient preview inside the recently created/opened note (ZERO premature POST)
    const orderBActive = Boolean(
      resolved.sameCard
      && !noteComposing
      && !hasTypedNew
      && sig !== suppressAutoQuoteKey
      && (!editingId || editingId === recentQuoteTargetId)
      && isOrderBEligibleNote(recentQuoteTargetId, resolved.entryId)
    );
    if (orderBActive) {
      const changedPreview = (
        pendingEditQuoteForId !== recentQuoteTargetId
        || pendingEditQuoteText !== nextQuote
      );
      pendingEditQuoteForId = recentQuoteTargetId;
      pendingEditQuoteText = nextQuote;
      pendingEditQuoteRange = nextRange;
      if (changedPreview) {
        renderOrderBPreviewInPlace(recentQuoteTargetId, nextQuote);
      }
    } else if (
      !editingId
      && !noteComposing
      && !hasTypedNew
      && (!pendingQuote || pendingQuoteAuto)
      && sig !== suppressAutoQuoteKey
    ) {
      if (recentQuoteTargetId && (!resolved.sameCard || resolved.entryId !== recentQuoteTargetEntryId)) {
        clearOrderBTarget();
      }
      const targetEnd = resolved.endEntryId || resolved.entryId;
      const shouldUpdateCards = !resolved.sameCard || !inSel(resolved.entryId) || selRangeAuto;
      const cardsChanged = shouldUpdateCards
        ? syncSelectedCardsInPlace(resolved.entryId, targetEnd)
        : false;
      if (cardsChanged) selRangeAuto = true;
      const quoteChanged = (
        pendingQuote !== nextQuote
        || pendingQuoteSourceId !== resolved.entryId
        || pendingQuoteSourceEndId !== targetEnd
        || !pendingQuoteAuto
      );
      pendingQuote = nextQuote;
      pendingQuoteRange = nextRange;
      pendingQuoteSourceId = resolved.entryId;
      pendingQuoteSourceEndId = targetEnd;
      pendingQuoteAuto = true;
      if (cardsChanged) {
        renderConflictBanner();
        renderLegacyDraftBanner();
      }
      if (cardsChanged || quoteChanged) {
        renderAside(false);
      }
    }

    const e = E(resolved.entryId);
    const canPlaySeg = Boolean(resolved.sameCard && e && canPlayEntry(e) && resolved.audioRange);
    if ($('fbPlay')) $('fbPlay').style.display = canPlaySeg ? '' : 'none';
    if ($('fbSep')) $('fbSep').style.display = canPlaySeg ? '' : 'none';
    activeFloatSelection = resolved;
    fb.classList.add('show');
    const range = sel && typeof sel.getRangeAt === 'function' && sel.rangeCount > 0 ? sel.getRangeAt(0) : null;
    positionFloatBar(range);
  }

  if (typeof document.addEventListener === 'function' && fb) {
    document.addEventListener('mousedown', ev => {
      const t = ev && ev.target;
      if (t && typeof fb.contains === 'function' && fb.contains(t)) return;
      if (!ev || ev.button === undefined || ev.button === 0) pointerSelecting = true;
      lastPointerDownInAside = Boolean(t && typeof t.closest === 'function' && t.closest('#aside'));
      if (!lastPointerDownInAside) skipNextCollapseQuoteClear = false;
    });
    document.addEventListener('mouseup', ev => {
      pointerSelecting = false;
      if ((typeof fb.contains === 'function' && fb.contains(ev.target)) || ev.shiftKey || scrubbing) return;
      clearTimeout(selChangeTimer);
      setTimeout(() => handleSelectionChange(ev && ev.target), 0);
    });
    document.addEventListener('pointercancel', () => { pointerSelecting = false; });
    document.addEventListener('selectionchange', () => {
      if (scrubbing || pointerSelecting) return;
      const tag = typeof document !== 'undefined' && document.activeElement && document.activeElement.tagName;
      if (tag && /INPUT|TEXTAREA/.test(tag)) return;
      clearTimeout(selChangeTimer);
      selChangeTimer = setTimeout(() => {
        if (scrubbing || pointerSelecting) return;
        const curTag = typeof document !== 'undefined' && document.activeElement && document.activeElement.tagName;
        if (curTag && /INPUT|TEXTAREA/.test(curTag)) return;
        handleSelectionChange(null);
      }, 80);
    });
    fb.addEventListener('mousedown', ev => { if (ev.preventDefault) ev.preventDefault(); });
  }
  if ($('fbPlay')) {
    $('fbPlay').addEventListener('click', () => {
      const info = activeFloatSelection;
      if (fb && fb.classList) fb.classList.remove('show');
      activeFloatSelection = null;
      // Preserve pendingQuote or Order B preview ONLY when it originates from the exact card being auditioned
      const quoteMatchesPlayCard = Boolean(
        info
        && info.sameCard
        && (
          (pendingQuote && pendingQuoteSourceId === info.entryId && pendingQuoteSourceEndId === info.entryId)
          || (pendingEditQuoteForId && recentQuoteTargetEntryId === info.entryId)
        )
      );
      if (quoteMatchesPlayCard) skipNextCollapseQuoteClear = true;
      const s = typeof getSelection === 'function' ? getSelection() : null;
      if (s && s.removeAllRanges) s.removeAllRanges();
      if (!info || !info.sameCard || !info.audioRange) {
        flushPendingScriptRerender();
        return;
      }
      if (!(isSingle() && selA === info.entryId)) {
        if (quoteMatchesPlayCard) {
          const cardsChanged = syncSelectedCardsInPlace(info.entryId, info.entryId);
          selRangeAuto = false;
          flushPendingScriptRerender();
          if (cardsChanged) {
            renderConflictBanner();
            renderLegacyDraftBanner();
            renderAside(false);
          }
        } else {
          setSel(info.entryId, info.entryId);
        }
      } else {
        flushPendingScriptRerender();
      }
      playSegment(info.entryId, info.audioRange[0], info.audioRange[1], '选区');
    });
  }
  if ($('fbQuote')) {
    $('fbQuote').addEventListener('click', () => {
      const info = activeFloatSelection;
      if (fb && fb.classList) fb.classList.remove('show');
      activeFloatSelection = null;
      const s = typeof getSelection === 'function' ? getSelection() : null;
      if (s && s.removeAllRanges) s.removeAllRanges();
      if (!info || !info.entryId) {
        flushPendingScriptRerender();
        return;
      }
      const nextQuote = info.text;
      const nextRange = info.sameCard ? normalizeQuoteRange(info.quoteRange) : null;
      if (info.sameCard && isOrderBEligibleNote(recentQuoteTargetId, info.entryId)) {
        const targetId = recentQuoteTargetId;
        flushPendingScriptRerender();
        suppressAutoQuoteKey = '';
        skipNextCollapseQuoteClear = false;
        if (commitOrderBPreview(targetId, nextQuote, nextRange, true)) {
          editingId = targetId;
          renderAside(false);
          return;
        }
      }
      if (!info.sameCard && info.endEntryId) {
        setSel(info.entryId, info.endEntryId);
      } else if (!inSel(info.entryId)) {
        setSel(info.entryId, info.entryId);
      } else {
        clearOrderBTarget();
        flushPendingScriptRerender();
      }
      suppressAutoQuoteKey = '';
      skipNextCollapseQuoteClear = false;
      pendingQuote = nextQuote;
      pendingQuoteRange = nextRange;
      pendingQuoteSourceId = info.entryId;
      pendingQuoteSourceEndId = info.endEntryId || info.entryId;
      pendingQuoteAuto = false;
      selRangeAuto = false;
      editingId = null;
      renderAside(true);
    });
  }

  // Main scroll spy
  let scrollRaf = 0;
  if ($('main')) {
    $('main').addEventListener('scroll', () => {
      if (fb && fb.classList) fb.classList.remove('show');
      if (scrollRaf || typeof requestAnimationFrame !== 'function') return;
      scrollRaf = requestAnimationFrame(() => {
        scrollRaf = 0;
        const top = $('main').scrollTop + 60;
        let c = curCh;
        if (typeof document.querySelectorAll === 'function') {
          document.querySelectorAll('.chapter').forEach(h => {
            if (h.offsetTop - $('main').offsetTop <= top) c = h.dataset.chap;
          });
        }
        if (c !== curCh) { curCh = c; renderNav(); }
      });
    });
  }

  // Right pane inline note creation, editing, deletion, and undo (fresh ID!)
  function createNoteFromNewText(t) {
    if (!t || !String(t.value || '').trim()) return;
    const r = selRange();
    if (!r) return;
    const ts = Date.now();
    const ids = idsBetween(r[0], r[1]);
    const n = normalizeComment({
      id: newCommentId(),
      entryId: r[0],
      endEntryId: r[1],
      entryIds: ids,
      rangeLabel: rangeLabelFor(r[0], r[1]),
      text: t.value,
      quote: pendingQuote,
      quoteRange: pendingQuote ? pendingQuoteRange : null,
      status: '',
      created: nowHm(),
      createdTs: ts,
      updatedTs: ts,
    });
    comments.push(n);
    dirtyCommentUpserts.set(n.id, { op: { ...n }, baseRev: 0, editGen: ++editGenCounter });
    pendingQuote = '';
    pendingQuoteRange = null;
    pendingQuoteSourceId = '';
    pendingQuoteSourceEndId = '';
    pendingQuoteAuto = false;
    editingId = n.id;
    if (r[0] === r[1] && !n.quote) {
      recentQuoteTargetId = n.id;
      recentQuoteTargetEntryId = r[0];
      clearOrderBPreview(true);
    } else {
      clearOrderBTarget();
    }

    const box = $('newNote');
    if (box && box.classList && typeof box.insertAdjacentHTML === 'function') {
      box.classList.remove('new');
      box.classList.add('editing');
      box.removeAttribute('id');
      box.dataset.note = n.id;
      const qx = box.querySelector && box.querySelector('#qx');
      if (qx && qx.remove) qx.remove();
      t.removeAttribute('id');
      t.dataset.edit = n.id;
      t.placeholder = '';
      box.insertAdjacentHTML('beforeend', `<div class="n-foot"><span>${esc(n.created)} · 边写边保存</span><button type="button" class="n-del" data-del="${esc(n.id)}">删除</button></div>`);
      box.insertAdjacentHTML('afterend', newNoteHTML());
    }
    persist(false);
    refreshCards(ids);
    renderNav();
  }

  function deleteCommentById(cid, withToast) {
    const idx = comments.findIndex(x => x.id === cid);
    if (idx < 0) return;
    const removed = comments[idx];
    const affectedIds = Array.isArray(removed.entryIds) && removed.entryIds.length
      ? removed.entryIds
      : idsBetween(removed.entryId, removed.endEntryId || removed.entryId);
    comments.splice(idx, 1);
    if (!deletedIds.includes(cid)) deletedIds.push(cid);
    dirtyCommentUpserts.delete(cid);
    dirtyCommentDeletes.add(cid);
    removeConflictsMatching(x => x && x.kind === 'comment' && x.commentId === cid);
    editingId = null;
    if (cid === recentQuoteTargetId || cid === pendingEditQuoteForId) {
      clearOrderBTarget();
    }
    lastDeleted = { ...removed };
    persist(true);
    refreshCards(affectedIds);
    renderNav();
    renderConflictBanner();
    renderAside(false);
    if (withToast) toast(`已删除 1 条${NOUN}`, true);
  }

  if ($('asideBody')) {
    $('asideBody').addEventListener('compositionstart', () => { noteComposing = true; });
    $('asideBody').addEventListener('compositionend', ev => {
      noteComposing = false;
      const t = ev && ev.target;
      if (!t) return;
      if (t.id === 'newText') {
        autosize(t);
        createNoteFromNewText(t);
      } else if (t.dataset && t.dataset.edit) {
        const n = NOTE(t.dataset.edit);
        if (!n) return;
        const baseRev = dirtyCommentUpserts.has(n.id) ? dirtyCommentUpserts.get(n.id).baseRev : currentCommentServerRev(n.id);
        n.text = t.value;
        n.updated = nowHm();
        n.updatedTs = Date.now();
        dirtyCommentUpserts.set(n.id, { op: { ...n }, baseRev, editGen: ++editGenCounter });
        autosize(t);
        persist(false);
      }
    });
    $('asideBody').addEventListener('input', ev => {
      const t = ev && ev.target;
      if (!t) return;
      autosize(t);
      if (noteComposing) return;
      if (t.id === 'newText') {
        createNoteFromNewText(t);
        return;
      }
      if (t.dataset && t.dataset.edit) {
        const n = NOTE(t.dataset.edit);
        if (!n) return;
        const baseRev = dirtyCommentUpserts.has(n.id) ? dirtyCommentUpserts.get(n.id).baseRev : currentCommentServerRev(n.id);
        n.text = t.value;
        n.updated = nowHm();
        n.updatedTs = Date.now();
        dirtyCommentUpserts.set(n.id, { op: { ...n }, baseRev, editGen: ++editGenCounter });
        persist(false);
      }
    });
    $('asideBody').addEventListener('keydown', ev => {
      const t = ev && ev.target;
      if (t && t.dataset && t.dataset.edit && (ev.key === 'Escape' || ((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter'))) {
        if (ev.preventDefault) ev.preventDefault();
        const next = ev.key === 'Enter';
        if (t.blur) t.blur();
        if (next) setTimeout(() => { if ($('newText') && $('newText').focus) $('newText').focus(); }, 0);
      }
    });
    $('asideBody').addEventListener('mousedown', ev => {
      const t = ev && ev.target;
      if (t && t.dataset && (t.dataset.clearQuote || t.dataset.previewQx)) {
        if (ev.preventDefault) ev.preventDefault();
      }
    });
    $('asideBody').addEventListener('focusin', ev => {
      const t = ev && ev.target;
      if (t && t.id === 'newText') {
        clearOrderBTarget();
      }
    });
    $('asideBody').addEventListener('focusout', ev => {
      const t = ev && ev.target;
      if (!t || !t.dataset || !t.dataset.edit) return;
      const id = t.dataset.edit;
      setTimeout(() => {
        if (editingId !== id) return;
        editingId = null;
        const n = NOTE(id);
        if (n && !String(n.text || '').trim()) {
          deleteCommentById(id, false);
          return;
        }
        if (apiUrl && dirtyCommentUpserts.has(id)) persist(true);
        const focusNew = typeof document !== 'undefined' && document.activeElement && document.activeElement.id === 'newText';
        if (focusNew) clearOrderBTarget();
        renderAside(focusNew);
      }, 0);
    });
    $('asideBody').addEventListener('click', ev => {
      const t = ev && ev.target;
      if (!t) return;
      if (t.dataset && t.dataset.previewQx) {
        const curSel = typeof getSelection === 'function' ? getSelection() : null;
        const curInfo = activeFloatSelection || resolveSelectionAudioRange(curSel, entById);
        suppressAutoQuoteKey = selectionSignature(curInfo);
        skipNextCollapseQuoteClear = false;
        clearOrderBPreview(true);
        return;
      }
      if (t.dataset && t.dataset.clearQuote) {
        const cid = t.dataset.clearQuote;
        const n = NOTE(cid);
        if (n) {
          const baseRev = dirtyCommentUpserts.has(n.id) ? dirtyCommentUpserts.get(n.id).baseRev : currentCommentServerRev(n.id);
          n.quote = '';
          delete n.quoteRange;
          n.updated = nowHm();
          n.updatedTs = Date.now();
          dirtyCommentUpserts.set(n.id, { op: { ...n }, baseRev, editGen: ++editGenCounter });
          const isSingleNote = (!n.endEntryId || n.endEntryId === n.entryId) && (!Array.isArray(n.entryIds) || n.entryIds.length <= 1);
          if (isSingleNote && isSingle() && selA === n.entryId) {
            recentQuoteTargetId = n.id;
            recentQuoteTargetEntryId = n.entryId;
          }
          persist(false);
          renderAside(false);
        }
        return;
      }
      const previewEl = typeof t.closest === 'function' ? t.closest('[data-preview-quote]') : null;
      const open = typeof t.closest === 'function' ? t.closest('[data-open]') : null;
      const targetNoteId = (open && open.dataset.open) || (previewEl && previewEl.dataset.previewQuote) || '';
      if (targetNoteId) {
        if (pendingEditQuoteForId === targetNoteId) {
          commitOrderBPreview(targetNoteId, undefined, undefined, false);
        } else {
          const n = NOTE(targetNoteId);
          const isSingleNote = Boolean(
            n
            && (!n.endEntryId || n.endEntryId === n.entryId)
            && (!Array.isArray(n.entryIds) || n.entryIds.length <= 1)
          );
          if (isSingleNote && isSingle() && selA === n.entryId && !String(n.quote || '').trim()) {
            recentQuoteTargetId = n.id;
            recentQuoteTargetEntryId = n.entryId;
            clearOrderBPreview(true);
          } else {
            clearOrderBTarget();
          }
        }
        editingId = targetNoteId;
        if (fb && fb.classList) fb.classList.remove('show');
        renderAside(false);
        return;
      }
      if (t.dataset && t.dataset.del) {
        deleteCommentById(t.dataset.del, true);
        return;
      }
      if (t.id === 'qx') {
        const curSel = typeof getSelection === 'function' ? getSelection() : null;
        const curInfo = activeFloatSelection || resolveSelectionAudioRange(curSel, entById);
        suppressAutoQuoteKey = selectionSignature(curInfo);
        skipNextCollapseQuoteClear = false;
        pendingQuote = '';
        pendingQuoteRange = null;
        pendingQuoteSourceId = '';
        pendingQuoteSourceEndId = '';
        pendingQuoteAuto = false;
        renderAside(true);
        return;
      }
      const go = typeof t.closest === 'function' ? t.closest('[data-go]') : null;
      if (go) {
        const n = NOTE(go.dataset.go);
        if (n) setSel(n.entryId, n.endEntryId || n.entryId, n.entryId);
      }
    });
  }

  // Undo deletion: ALWAYS creates a brand-new unique commentId (never reuses tombstoned old ID!)
  if ($('toastUndo')) {
    $('toastUndo').addEventListener('click', () => {
      if (!lastDeleted) return;
      const old = lastDeleted;
      lastDeleted = null;
      if ($('toast') && $('toast').classList) $('toast').classList.remove('show');
      const ts = Date.now();
      const restored = normalizeComment({
        id: newCommentId(),
        entryId: old.entryId,
        endEntryId: old.endEntryId || old.entryId,
        entryIds: Array.isArray(old.entryIds) && old.entryIds.length ? [...old.entryIds] : idsBetween(old.entryId, old.endEntryId || old.entryId),
        rangeLabel: old.rangeLabel || rangeLabelFor(old.entryId, old.endEntryId || old.entryId),
        quote: old.quote || '',
        quoteRange: old.quote ? old.quoteRange : null,
        status: old.status || '',
        text: old.text,
        created: old.created || nowHm(),
        createdTs: ts,
        updatedTs: ts,
      });
      if (!restored) return;
      comments.push(restored);
      dirtyCommentUpserts.set(restored.id, { op: { ...restored }, baseRev: 0, editGen: ++editGenCounter });
      persist(true);
      refreshCards(restored.entryIds);
      renderNav();
      renderAside(false);
    });
  }

  // Keyboard shortcuts: ↑/↓ change segment, Space play/pause, ←/→ seek ±2s, Esc deselect
  if (typeof document.addEventListener === 'function') {
    document.addEventListener('keydown', ev => {
      const tag = document.activeElement && document.activeElement.tagName;
      if (tag && /INPUT|TEXTAREA/.test(tag)) return;
      if (ev.key === 'Escape' && (selA || player)) {
        if (selA) setSel(null, null);
        else stopPlayer();
        return;
      }
      if (ev.code === 'Space' && isSingle() && canPlayEntry(E(selA))) {
        if (ev.preventDefault) ev.preventDefault();
        const sel = typeof getSelection === 'function' ? getSelection() : null;
        const resolved = resolveSelectionAudioRange(sel, entById);
        if (resolved && resolved.sameCard && resolved.entryId === selA && resolved.audioRange) {
          liveSelRange = resolved;
        }
        togglePlay(selA);
        return;
      }
      if ((ev.key === 'ArrowLeft' || ev.key === 'ArrowRight') && isSingle() && canPlayEntry(E(selA))) {
        if (ev.preventDefault) ev.preventDefault();
        seekByDelta(ev.key === 'ArrowRight' ? 2 : -2);
        return;
      }
      if (ev.key !== 'ArrowDown' && ev.key !== 'ArrowUp') return;
      const vis = entries.filter(visible);
      if (!vis.length) return;
      if (ev.preventDefault) ev.preventDefault();
      const step = ev.key === 'ArrowDown' ? 1 : -1;
      const cur = ev.shiftKey ? selB : selA;
      let i = vis.findIndex(x => x.id === cur);
      i = i < 0 ? 0 : Math.max(0, Math.min(vis.length - 1, i + step));
      if (ev.shiftKey && selA) setSel(selA, vis[i].id, vis[i].id);
      else setSel(vis[i].id, vis[i].id, vis[i].id);
    });
  }

  // Lifecycle & cross-tab recovery hooks
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('blur', () => { pointerSelecting = false; });
    window.addEventListener('focus', () => {
      syncImportedLegacyDraftsFromStorage();
      renderLegacyDraftBanner();
      if (apiUrl) pullFromServerNow();
    });
    window.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        syncImportedLegacyDraftsFromStorage();
        renderLegacyDraftBanner();
        if (apiUrl) pullFromServerNow();
      } else if (document.visibilityState === 'hidden') {
        if (apiUrl) pushToServerNow(true);
      }
    });
    window.addEventListener('storage', ev => {
      if (ev && ev.key === IMPORTED_DRAFT_KEY) {
        syncImportedLegacyDraftsFromStorage();
        renderLegacyDraftBanner();
      }
    });
    window.addEventListener('pagehide', () => {
      const store = getSafeLocalStorage();
      if (store) {
        try { tabRecovery.markClosed(store, RECOVERY_BUCKET_PREFIX, TAB_INSTANCE_ID, Date.now()); } catch (_) {}
      }
      if (apiUrl) pushToServerNow(true);
    });
    window.addEventListener('beforeunload', () => {
      const store = getSafeLocalStorage();
      if (store) {
        try { tabRecovery.markClosed(store, RECOVERY_BUCKET_PREFIX, TAB_INSTANCE_ID, Date.now()); } catch (_) {}
      }
      if (apiUrl) pushToServerNow(true);
    });
  }

  setInterval(() => {
    if (unresolvedConflicts.length > 0 || hasPendingOps()) {
      persistLocalOnly();
    }
  }, 5000);

  // Boot
  initChrome();
  loadLocal();
  renderNav();
  renderRhythmBar();
  renderScript(false);
  renderConflictBanner();
  renderLegacyDraftBanner();
  renderAside(false);
  updateHeaderSaveState();
  detectAndSyncServerOnBoot();
})();
