/* ============================================================================
 * script-roughcut 交互审阅页逻辑引擎（与主题样式层完全解耦）
 *
 * 特性：
 * - 零外部依赖，离线 file:// 双击即用；接入 serve_review.py 后自动直连实时存档
 * - 首页检测到 ?token= 立即通过 history.replaceState 清除地址栏令牌
 * - 基于服务端单调 state_revision 与 per-entry baseRev 的无时钟依赖并发合并
 * - state_revision 优先的乱序快照规则 + 单在途序列化 POST 队列 + 写入确认/冲突解耦
 * - 五重防丢保护（点当前段不清空 / 切段保留草稿 / IME 安全 / 误删快照 / 多端同步）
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

  // Pure revision-first snapshot ordering controller (also exported for automated tests)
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
        ? [String(cf.localComment.status || ''), String(cf.localComment.text || ''), String(cf.localComment.quote || '')]
        : null;
      return `comment:${String(cf.commentId || '')}|${JSON.stringify(lc)}`;
    }
    const ld = cf.localDraft && typeof cf.localDraft === 'object'
      ? [String(cf.localDraft.status || ''), String(cf.localDraft.text || ''), String(cf.localDraft.quote || '')]
      : null;
    return `draft:${String(cf.entryId || '')}|${String(cf.action || 'upsert')}|${JSON.stringify(ld)}`;
  }

  // Pure batch-acknowledgement & conflict reconciliation helper (also exported for automated tests)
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

    // 2. Comment upserts (tombstones always win; stop retry on conflict; advance baseRev on newer in-flight edits)
    for (const [cid, gen] of batch.meta.commentUpsertGens.entries()) {
      const cur = dirtyCommentUpserts.get(cid);
      const cf = conflictByCommentId.get(cid);
      if (cf) {
        dirtyCommentUpserts.delete(cid);
        if (knownDeleted.has(cid)) {
          // Newer authoritative state already deleted this comment: tombstone wins, never register stale conflict.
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

    // Reconcile any newly recorded conflict against an already-newer in-memory authoritative snapshot
    if (currentAuthoritativeState) {
      refreshConflictsWithRemote(unresolvedConflicts, currentAuthoritativeState);
    }

    return recordedAnyConflict;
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

  // Per-instance localStorage recovery buckets (ZERO sessionStorage dependency, ZERO shared-key RMW race):
  // - Every page load creates a brand-new in-memory instanceId (immune to browser Duplicate Tab cloning)
  // - Each tab writes/deletes ONLY its own dedicated localStorage key (`<bucketPrefix><instanceId>`)
  // - Closing/reloading marks that instance key `closed=true`; reopening adopts ALL closed/stale buckets
  //   while preserving every distinct conflicting edit (never collapsing two different edits on the same target)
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
            // Live sibling tab (or original tab when duplicated): NEVER touch or steal its key!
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
              if (
                prev
                && (
                  prev.op.text !== item.op.text
                  || prev.op.status !== item.op.status
                  || prev.op.quote !== item.op.quote
                )
              ) {
                // Two closed tabs had different uncommitted edits to the same comment: preserve BOTH via conflict!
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

        // Write-before-delete: persist consolidated recovery under our own key BEFORE removing adopted keys!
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
              // Best-effort non-destructive cleanup: skip removing if a waking sibling tab
              // updated this key after we read it. Note: browser Web Storage lacks atomic CAS,
              // so multi-tab unsaved-draft recovery over localStorage remains a best-effort
              // known residual limitation when a suspended unclosed tab wakes mid-adoption.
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

  if (typeof window !== 'undefined') {
    window.__ROUGHCUT_REVIEW_SYNC_HELPER__ = {
      createSyncOrderTracker,
      makeConflictKey,
      reconcileBatchAck,
      refreshConflictsWithRemote,
      createTabRecoveryManager,
    };
  }

  const MODE = DATA.mode === 'reference' ? 'reference' : 'review';
  const IS_REF = MODE === 'reference';

  const DEFAULT_STATUSES = IS_REF
    ? ['剪辑备忘', '字幕校订', '垫画空镜', '切副机位', '音乐/音效', '待核实']
    : ['修改', '删减', '调序', '核实', '保留', '说明'];
  const STATUSES = Array.isArray(DATA.status_options) && DATA.status_options.length
    ? DATA.status_options
    : DEFAULT_STATUSES;
  const DEFAULT_STATUS = STATUSES[0];

  const STORAGE_PREFIX = 'rc_script_review:' + String(DATA.package_id || 'default');
  const KEY = STORAGE_PREFIX + ':comments';
  const DRAFT_KEY = STORAGE_PREFIX + ':drafts';
  const DEL_KEY = STORAGE_PREFIX + ':deleted';
  const SNAP_KEY = STORAGE_PREFIX + ':last_snapshot';
  const RECOVERY_BUCKET_PREFIX = STORAGE_PREFIX + ':tab_bucket:';
  const tabRecovery = createTabRecoveryManager();
  const TAB_INSTANCE_ID = tabRecovery.createInstanceId();

  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
  const $ = id => document.getElementById(id);
  const fmtMinSec = sec => {
    const t = Math.max(0, Math.round((Number(sec) || 0) * 10));
    const m = Math.floor(t / 600);
    const s = ((t % 600) / 10).toFixed(1).padStart(4, '0');
    return `${m}:${s}`;
  };
  const nowHm = () => new Date().toLocaleTimeString('zh-CN', { hour12: false });
  const safeFileStem = str => String(str || 'roughcut_script')
    .replace(/[《》【】<>:"/\\|?*\s]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 60) || 'roughcut_script';

  // Dynamic speaker class registry
  const speakerClassMap = new Map();
  let paletteIdx = 0;
  function spkClass(spk) {
    const name = String(spk || '').trim();
    if (!name) return 'spk-other';
    if (speakerClassMap.has(name)) return speakerClassMap.get(name);
    let cls;
    if (/编导|记者|采访|导演|主持人|旁白/.test(name)) {
      cls = 'spk-interviewer';
    } else {
      cls = 'spk-c' + (paletteIdx % 8);
      paletteIdx += 1;
    }
    speakerClassMap.set(name, cls);
    return cls;
  }

  const allSpeakersOrdered = [];
  for (const e of (DATA.entries || [])) {
    if (Array.isArray(e.turns) && e.turns.length) {
      for (const t of e.turns) {
        const s = String(t.speaker || '').trim();
        if (s && !speakerClassMap.has(s)) {
          spkClass(s);
          allSpeakersOrdered.push(s);
        }
      }
    } else if (e.person && (e.type === '同期声' || e.type === '解说')) {
      for (const part of String(e.person).split('/').map(x => x.trim()).filter(Boolean)) {
        if (!speakerClassMap.has(part)) {
          spkClass(part);
          allSpeakersOrdered.push(part);
        }
      }
    }
  }

  function renderScriptBody(e) {
    if ((e.type === '同期声' || e.type === '解说') && Array.isArray(e.turns) && e.turns.length) {
      return e.turns.map(t => (
        `<div class="turn-line"><span class="spk-tag ${spkClass(t.speaker)}">${esc(t.speaker)}：</span><span class="turn-text">${esc(t.text)}</span></div>`
      )).join('');
    }
    return esc(e.text);
  }

  let comments = [];
  let drafts = {};
  let deletedIds = [];
  let draftClearedRev = {};
  let lastSnapshot = null;
  let lastObservedInput = '';
  let isComposing = false;
  let apiUrl = '';
  let serverOnline = false;
  let serverMode = 'offline';
  let syncTimer = null;
  let active = 'all';
  let selected = null;
  let selectedQuote = '';
  let editingId = null;
  let editingBaseRev = 0;

  // Monotonic server-revision sync state & serialized POST queue
  const orderTracker = createSyncOrderTracker();
  let reqSeqCounter = 0;
  let postInFlight = false;
  let postQueued = false;
  const dirtyCommentUpserts = new Map(); // id -> { op, baseRev, editGen }
  const dirtyCommentDeletes = new Set(); // id
  const dirtyDraftUpserts = new Map();   // entryId -> { text, status, quote, baseRev, editGen }
  const dirtyDraftClears = new Map();    // entryId -> { baseRev, editGen }
  let editGenCounter = 0;
  let lastRemoteSnapshot = null;         // Pure highest-revision authoritative snapshot from server (never locally overlaid)
  let unresolvedConflicts = [];          // [{ key, kind, entryId, commentId?, server_rev, server_value, localDraft?, localComment? }]

  const sections = Array.isArray(DATA.sections) ? DATA.sections : [];
  const entries = Array.isArray(DATA.entries) ? DATA.entries : [];
  const sectionById = Object.fromEntries(sections.map(s => [s.id, s]));
  const subById = {};
  let totalSubCount = 0;
  for (const s of sections) {
    for (const ss of (s.subSections || [])) {
      subById[ss.id] = ss;
      totalSubCount += 1;
    }
  }
  const entById = Object.fromEntries(entries.map(e => [e.id, e]));
  const totalSeconds = Number(DATA.exact_total_seconds) || 0;

  function currentDraftServerRev(entryId) {
    const dRev = drafts[entryId] && Number.isInteger(drafts[entryId].rev) ? drafts[entryId].rev : 0;
    const cRev = Number.isInteger(draftClearedRev[entryId]) ? draftClearedRev[entryId] : 0;
    return Math.max(dRev, cRev);
  }

  function currentCommentServerRev(commentId) {
    const c = comments.find(x => x.id === commentId);
    return c && Number.isInteger(c.rev) ? c.rev : 0;
  }

  function hasPendingOps() {
    return (
      dirtyCommentUpserts.size > 0
      || dirtyCommentDeletes.size > 0
      || dirtyDraftUpserts.size > 0
      || dirtyDraftClears.size > 0
    );
  }

  function initChrome() {
    $('headerTitle').textContent = DATA.title || '成稿互动审阅';
    $('headerEyebrow').textContent = DATA.eyebrow || (
      IS_REF ? 'ROUGHCUT LOCKED REFERENCE · 定版精剪对照页' : 'ROUGHCUT EDITORIAL REVIEW · 成稿互动审阅页'
    );
    const voiceCnt = entries.filter(e => e.type === '同期声').length;
    const target = Array.isArray(DATA.target_range_seconds) && DATA.target_range_seconds.length === 2
      ? `${fmtMinSec(DATA.target_range_seconds[0])}—${fmtMinSec(DATA.target_range_seconds[1])}`
      : '';
    const versionDisplay = DATA.version_badge
      ? `${DATA.version_badge}${DATA.version ? ' · ' + DATA.version : ''}`
      : (DATA.version || '');
    $('headerSubtitle').textContent = DATA.subtitle || [
      versionDisplay,
      `精确总长 ${fmtMinSec(totalSeconds)}` + (target ? `（目标 ${target}）` : ''),
      `${voiceCnt} 段同期声`,
    ].filter(Boolean).join(' · ');

    $('navEyebrow').textContent = `CONTENT / ${sections.length} 大章` + (totalSubCount ? ` · ${totalSubCount} 小节` : '');
    $('summaryVersion').textContent = DATA.version_badge || DATA.version || '当前版';

    if (target) {
      $('summaryTargetRow').style.display = '';
      const stMap = { within_target: '达标', under_target: '偏短', over_target: '超限' };
      const stTxt = DATA.duration_status ? `（${stMap[DATA.duration_status] || DATA.duration_status}）` : '';
      $('summaryTarget').textContent = target + stTxt;
      const pill = $('durationPill');
      if (DATA.duration_status) {
        pill.style.display = '';
        pill.className = 'status-pill ' + (DATA.duration_status === 'within_target' ? 'ok' : 'warn');
        pill.textContent = (DATA.duration_status === 'within_target' ? '符合目标区间：' : '时长提醒：') + target;
      }
    }

    $('introEyebrow').textContent = IS_REF ? 'LOCKED SCRIPT · EDITING REFERENCE' : 'EDITORIAL DRAFT REVIEW';
    $('introTitle').textContent = DATA.intro_title || `${DATA.title || '成稿'}｜${versionDisplay || '审阅版'}`;
    const introBody = $('introBody');
    const paras = Array.isArray(DATA.intro_summary) && DATA.intro_summary.length
      ? DATA.intro_summary
      : [
          IS_REF
            ? '本页同期声与当前已定版粗剪时间线一一对应，仅供精剪与上字幕对照参考；底层原始转录与剪点原封未改。'
            : '点击左侧任意段落即可在右侧记录修改批注，底部可随时展开前后原始转录上下文；展示层校字与发言人前缀不改动底层粗剪转录。'
        ];
    introBody.innerHTML = paras.map(p => `<p>${esc(p)}</p>`).join('');

    if (allSpeakersOrdered.length) {
      const legend = $('speakerLegend');
      legend.style.display = 'flex';
      legend.innerHTML = '<span>发言人色标：</span>' + allSpeakersOrdered
        .map(s => `<span class="spk-tag ${spkClass(s)}">${esc(s)}：</span>`)
        .join('');
    }

    const footerLines = Array.isArray(DATA.footer_notes) && DATA.footer_notes.length
      ? DATA.footer_notes
      : ['工作流说明：本页仅作为展示层审阅与批注载体，展示层发言人前缀与校字标注不改动 Roughcut 底层原始转录及精确剪点。'];
    $('pageFooter').innerHTML = footerLines.map(l => esc(l)).join('<br>');

    const noun = IS_REF ? '笔记' : '批注';
    $('copyMd').textContent = `复制全部${noun}`;
    $('exportMd').textContent = `导出${noun} Markdown`;
    $('exportJson').textContent = `导出${noun} JSON`;
    $('importBtn').textContent = `导入${noun} JSON`;
    $('onlyNotesLabel').textContent = `只显示有${noun}段落`;
    $('summaryNoteLabel').textContent = `已存${noun}：`;
    $('panelEyebrow').textContent = IS_REF ? 'EDITING NOTES / 精剪备忘' : 'DIRECTOR NOTES / 审稿批注';
    $('panelTitle').textContent = IS_REF ? '剪辑对照笔记' : '逐段审阅批注';
    $('statusLabel').textContent = IS_REF ? '备忘类别' : '批注类型';
    $('commentLabel').textContent = `${noun}内容（自动暂存 · ⌘/Ctrl+Enter 保存）`;
    $('save').textContent = `保存本条${noun}`;
    $('notesListTitle').textContent = `本段${noun}`;

    $('status').innerHTML = STATUSES.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
  }

  function loadLocal() {
    const store = getSafeLocalStorage();
    if (!store) return;
    try { const t = JSON.parse(store.getItem(KEY) || '[]'); if (Array.isArray(t)) comments = t; } catch (_) {}
    try { const d = JSON.parse(store.getItem(DRAFT_KEY) || '{}'); if (d && typeof d === 'object' && !Array.isArray(d)) drafts = d; } catch (_) {}
    try { const del = JSON.parse(store.getItem(DEL_KEY) || '[]'); if (Array.isArray(del)) deletedIds = del; } catch (_) {}
    try { const sn = JSON.parse(store.getItem(SNAP_KEY) || 'null'); if (sn && typeof sn.text === 'string' && sn.text.trim()) lastSnapshot = sn; } catch (_) {}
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
        dirtyCommentUpserts.set(item.id, {
          op: item.op,
          baseRev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
          editGen: ++editGenCounter,
        });
        const idx = comments.findIndex(c => c && c.id === item.id);
        if (idx >= 0) {
          const cur = comments[idx];
          if (cur.text !== item.op.text || cur.status !== item.op.status || cur.quote !== item.op.quote) {
            comments[idx] = { ...cur, ...item.op };
            recoveredMutatedLocal = true;
          }
        } else {
          comments.push({ ...item.op });
          recoveredMutatedLocal = true;
        }
      }
      for (const item of pend.draftUpserts) {
        dirtyDraftUpserts.set(item.entryId, {
          text: String(item.text || ''),
          status: String(item.status || DEFAULT_STATUS),
          quote: String(item.quote || ''),
          baseRev: Number.isInteger(item.baseRev) ? item.baseRev : 0,
          editGen: ++editGenCounter,
        });
        if (item.text) {
          const cur = drafts[item.entryId];
          const nextStatus = String(item.status || DEFAULT_STATUS);
          const nextQuote = String(item.quote || '');
          if (!cur || cur.text !== item.text || cur.status !== nextStatus || cur.quote !== nextQuote) {
            drafts[item.entryId] = {
              text: String(item.text),
              status: nextStatus,
              quote: nextQuote,
              updatedTs: Date.now(),
            };
            recoveredMutatedLocal = true;
          }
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
  }

  function setSyncPill(cls, text) {
    const el = $('syncPill');
    el.className = 'sync-pill' + (cls ? ' ' + cls : '');
    el.textContent = text;
  }

  function setSaveMsg(msg) { $('saveMsg').textContent = msg; }

  function getActiveConflict() {
    if (!unresolvedConflicts.length) return null;
    const curKey = selected || '__unselected__';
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
    if (!banner) return;
    const cf = getActiveConflict();
    if (!cf) {
      banner.classList.remove('show');
      return;
    }
    const moreTxt = unresolvedConflicts.length > 1 ? `（共 ${unresolvedConflicts.length} 项待处理冲突）` : '';
    if (cf.kind === 'comment') {
      const serverTxt = cf.server_value && cf.server_value.text
        ? `服务端最新为「${cf.server_value.text.slice(0, 28)}…」`
        : '服务端已更新';
      const localTxt = cf.localComment && cf.localComment.text
        ? `；本端修改为「${cf.localComment.text.slice(0, 28)}…」`
        : '';
      $('conflictText').textContent =
        `检测到另一端已先修改段落 ${cf.entryId || '当前'} 的已保存批注（${serverTxt}${localTxt}）${moreTxt}。本端修改尚未落盘，请选择保留本端修改重提，或采纳服务端最新版：`;
    } else {
      const serverTxt = cf.server_value && cf.server_value.text
        ? `（服务端最新为「${cf.server_value.text.slice(0, 28)}…」）`
        : '（服务端已被另一端清空或保存）';
      const localIntent = (cf.action === 'clear' || !cf.localDraft)
        ? '本端清空操作尚未落盘，请选择保留本端清空重提'
        : '本端输入尚未落盘，请选择保留本端输入重提';
      $('conflictText').textContent =
        `检测到另一端已先更新段落 ${cf.entryId} 的草稿 ${serverTxt}${moreTxt}。${localIntent}，或采纳服务端最新版：`;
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
      if (lastSnapshot) store.setItem(SNAP_KEY, JSON.stringify(lastSnapshot));
      else store.removeItem(SNAP_KEY);
    } catch (_) {
      ok = false;
    }
    // Persist ONLY this page instance's dedicated bucket key (zero shared-key RMW race across tabs).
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

  function liveLabel() {
    return serverMode === 'lan' ? '● 已连主机实时存档' : '● 已连本机实时存档';
  }

  function projectStateFromRemote(remoteState) {
    if (!remoteState || remoteState.package_id !== DATA.package_id) return;
    // Always advance recorded conflict snapshots to this authoritative server state
    refreshConflictsWithRemote(unresolvedConflicts, remoteState);

    const remoteDeleted = new Set(Array.isArray(remoteState.deletedIds) ? remoteState.deletedIds : []);
    for (const cid of dirtyCommentDeletes) remoteDeleted.add(cid);
    deletedIds = [...remoteDeleted];

    const commentMap = new Map();
    for (const c of (remoteState.comments || [])) {
      if (c && c.id && !remoteDeleted.has(c.id)) commentMap.set(c.id, c);
    }
    // Re-overlay any un-acknowledged local comment upserts
    for (const [cid, rec] of dirtyCommentUpserts.entries()) {
      if (!remoteDeleted.has(cid)) commentMap.set(cid, rec.op);
    }
    comments = [...commentMap.values()].sort((a, b) => (a.createdTs || 0) - (b.createdTs || 0));

    const nextDrafts = { ...(remoteState.drafts || {}) };
    draftClearedRev = { ...(remoteState.draftClearedRev || {}) };

    // Re-overlay any un-acknowledged local draft edits/clears
    for (const [ek, rec] of dirtyDraftClears.entries()) {
      delete nextDrafts[ek];
    }
    for (const [ek, rec] of dirtyDraftUpserts.entries()) {
      nextDrafts[ek] = { text: rec.text, status: rec.status, quote: rec.quote, rev: rec.baseRev };
    }
    drafts = nextDrafts;

    // Update current textarea ONLY when not composing, not editing a comment, and no local dirty edit/conflict on current key
    const curKey = selected || '__unselected__';
    const hasDraftConflictHere = unresolvedConflicts.some(c => c.kind === 'draft' && c.entryId === curKey);
    if (!isComposing && !editingId && !dirtyDraftUpserts.has(curKey) && !dirtyDraftClears.has(curKey) && !hasDraftConflictHere) {
      const targetD = drafts[curKey];
      const nextVal = targetD && targetD.text ? targetD.text : '';
      if ($('comment').value !== nextVal) {
        $('comment').value = nextVal;
        lastObservedInput = nextVal;
        if (targetD && targetD.status) $('status').value = targetD.status;
      }
    }

    persistLocalOnly();
    renderConflictBanner();
    refreshStats();
    updateDraftMeta();
    render();
    panelRender();
  }

  function applyAuthoritativeSnapshot(remoteState, reqSeq) {
    if (!remoteState || remoteState.package_id !== DATA.package_id) return false;
    const rev = Number.isInteger(remoteState.state_revision) ? remoteState.state_revision : 0;
    if (!orderTracker.shouldApplySnapshot(rev, reqSeq)) {
      return false;
    }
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
      meta: {
        commentUpsertGens: new Map(),
        draftUpsertGens: new Map(),
        draftClearGens: new Map(),
        deletedIds: new Set(dirtyCommentDeletes),
      },
    };
    for (const [cid, rec] of dirtyCommentUpserts.entries()) {
      batch.upsertComments.push({ ...rec.op, baseRev: rec.baseRev });
      batch.meta.commentUpsertGens.set(cid, rec.editGen);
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
      unresolvedConflicts,
    });
    persistLocalOnly();
    renderConflictBanner();
    return hadConflicts;
  }

  async function pullFromServerNow() {
    if (!apiUrl) return;
    const seq = ++reqSeqCounter;
    try {
      const res = await fetch(apiUrl, { cache: 'no-store' });
      if (res.status === 409) {
        setSyncPill('warn', '检测到新版本，请刷新页面');
        setSaveMsg('检测到新版本已发布，请按 ⌘R / F5 刷新页面载入最新版（当前未保存输入已本机暂存）。');
        return;
      }
      if (res.status === 403) {
        setSyncPill('warn', '访问令牌已失效');
        setSaveMsg('访问令牌失效或会话已过期，请从最新授权链接重新打开页面。');
        return;
      }
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const remote = await res.json();
      serverOnline = true;
      applyAuthoritativeSnapshot(remote, seq);
      if (unresolvedConflicts.length) {
        setSyncPill('warn', '存在并发冲突待处理');
        renderConflictBanner();
      } else {
        setSyncPill('online', liveLabel());
      }
    } catch (_) {
      serverOnline = false;
      setSyncPill('warn', '实时服务暂未连通（已本机暂存）');
    }
  }

  async function pushToServerNow(useBeacon = false) {
    if (!apiUrl) return;
    if (!hasPendingOps()) return;

    if (useBeacon && navigator.sendBeacon) {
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
        },
      });
      try {
        navigator.sendBeacon(apiUrl, new Blob([payloadStr], { type: 'text/plain;charset=utf-8' }));
      } catch (_) {}
      return;
    }

    if (postInFlight) {
      postQueued = true;
      return;
    }

    postInFlight = true;
    setSyncPill('saving', '正在保存…');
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
        setSyncPill('warn', '检测到新版本，请刷新页面');
        setSaveMsg('检测到新版本已发布，请按 ⌘R / F5 刷新页面载入最新版（当前未保存输入已本机暂存）。');
        return;
      }
      if (res.status === 403) {
        serverOnline = false;
        setSyncPill('warn', '访问令牌已失效');
        setSaveMsg('访问令牌失效或会话已过期，请从最新授权链接重新打开页面。');
        return;
      }
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const body = await res.json();
      serverOnline = true;
      // Handle write ack, baseRev advancement & conflicts independently of snapshot ordering
      const hadConflicts = acknowledgeBatchOps(batch, body.conflicts || [], body.state || null);
      const applied = body.state ? applyAuthoritativeSnapshot(body.state, seq) : false;
      if (!applied && lastRemoteSnapshot) {
        // Re-project from the already-newer authoritative snapshot after evicting acked/conflicted dirty ops.
        projectStateFromRemote(lastRemoteSnapshot);
      }
      const t = nowHm();
      if (hadConflicts || unresolvedConflicts.length > 0) {
        setSyncPill('warn', '存在并发冲突待处理');
        $('draftSaveStatus').textContent = '存在冲突，尚未落盘（请处理上方提示）';
        setSaveMsg('检测到另一端已先修改同一内容，本端修改已暂存但尚未落盘，请在上方冲突栏选择保留本端或采纳服务端最新版。');
      } else {
        setSyncPill('online', `${liveLabel()} ${t}`);
        $('draftSaveStatus').textContent = `已落盘保存 ${t}`;
        if ($('saveMsg').textContent.includes('等待实时存档确认') || $('saveMsg').textContent.includes('尚未落盘')) {
          setSaveMsg(`已实时落盘保存（${t}）。`);
        }
      }
    } catch (_) {
      serverOnline = false;
      setSyncPill('warn', '实时服务暂未连通（已本机暂存）');
      $('draftSaveStatus').textContent = `已浏览器暂存 ${nowHm()}`;
    } finally {
      postInFlight = false;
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
    const localOk = persistLocalOnly();
    refreshStats();
    if (apiUrl) {
      if (immediateServer) { clearTimeout(syncTimer); pushToServerNow(false); }
      else scheduleServerSync(350);
    } else if (!localOk) {
      setSaveMsg('当前环境限制本地存储，请及时点右上角导出 JSON。');
    } else {
      $('draftSaveStatus').textContent = `已浏览器本地暂存 ${nowHm()}`;
    }
  }

  function maybeShowIframeBanner() {
    if (window.self === window.top) return;
    let url = '';
    if (serverMode === 'lan' && DATA.lan_url) {
      url = DATA.lan_url;
    } else if (location.protocol === 'http:' || location.protocol === 'https:') {
      url = location.href;
    } else if (DATA.lan_url) {
      url = DATA.lan_url;
    }
    if (!url) return;
    $('externalUrlText').textContent = url;
    $('openExternalUrl').href = url;
    $('iframeBanner').classList.add('show');
    $('copyExternalUrl').onclick = async () => {
      try {
        await navigator.clipboard.writeText(url);
        $('copyExternalUrl').textContent = '已复制！去浏览器粘贴打开';
      } catch (_) {
        prompt('请复制以下地址到系统浏览器打开：', url);
      }
    };
  }

  async function detectAndSyncServerOnBoot() {
    if (location.protocol !== 'http:' && location.protocol !== 'https:') {
      apiUrl = '';
      serverMode = 'offline';
      setSyncPill('', '离线模式 · 浏览器本地暂存');
      setSaveMsg('当前为离线审阅文件，所有批注自动保存在本机浏览器，完成后请点右上角导出 JSON。');
      maybeShowIframeBanner();
      return;
    }
    try {
      const hRes = await fetch('/api/health', { cache: 'no-store' });
      if (!hRes.ok) throw new Error('no health');
      const health = await hRes.json();
      if (!health || !health.ok || (health.package_id && health.package_id !== DATA.package_id)) {
        throw new Error('health mismatch');
      }
      apiUrl = '/api/state';
      serverMode = health.mode === 'lan' ? 'lan' : 'local';
      const dl = $('downloadHtmlLink');
      if (dl) {
        dl.style.display = '';
        dl.download = DATA.download_filename || `${safeFileStem(DATA.title)}_互动审阅.html`;
      }
    } catch (_) {
      apiUrl = '';
      serverMode = 'offline';
      setSyncPill('', '静态页面 · 浏览器本地暂存');
      maybeShowIframeBanner();
      return;
    }

    maybeShowIframeBanner();

    const seq = ++reqSeqCounter;
    try {
      const res = await fetch(apiUrl, { cache: 'no-store' });
      if (res.status === 403) {
        setSyncPill('warn', '访问令牌已失效');
        setSaveMsg('访问令牌失效或会话已过期，请从最新授权链接重新打开页面。');
        return;
      }
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const remote = await res.json();
      if (!remote || remote.package_id !== DATA.package_id) {
        throw new Error('remote package_id mismatch');
      }
      serverOnline = true;

      // Refresh persisted unresolved conflicts against latest remote state so refresh never drops them
      const remoteCommentsById = new Map((remote.comments || []).filter(c => c && c.id).map(c => [c.id, c]));
      const remoteDelSet = new Set(remote.deletedIds || []);
      const remoteDrafts = remote.drafts || {};
      const remoteCleared = remote.draftClearedRev || {};
      refreshConflictsWithRemote(unresolvedConflicts, remote);

      // Queue any purely offline local comments/drafts not yet on server (never using clock ordering)
      for (const id of (deletedIds || [])) {
        if (!remoteDelSet.has(id)) dirtyCommentDeletes.add(id);
      }
      for (const c of (comments || [])) {
        if (
          c && c.id
          && !remoteDelSet.has(c.id)
          && !remoteCommentsById.has(c.id)
          && !dirtyCommentUpserts.has(c.id)
        ) {
          dirtyCommentUpserts.set(c.id, { op: c, baseRev: 0, editGen: ++editGenCounter });
        }
      }
      for (const [ek, dv] of Object.entries(drafts || {})) {
        if (!dv || !String(dv.text || '').trim()) continue;
        if (!remoteDrafts[ek] && !remoteCleared[ek] && !dirtyDraftUpserts.has(ek)) {
          dirtyDraftUpserts.set(ek, {
            text: dv.text,
            status: dv.status || DEFAULT_STATUS,
            quote: dv.quote || '',
            baseRev: 0,
            editGen: ++editGenCounter,
          });
        }
      }

      applyAuthoritativeSnapshot(remote, seq);
      renderConflictBanner();
      if (unresolvedConflicts.length) {
        setSyncPill('warn', '存在并发冲突待处理');
        $('draftSaveStatus').textContent = '存在冲突，尚未落盘（请处理上方提示）';
        setSaveMsg('已恢复上次未处理的并发冲突，请在上方冲突栏选择保留本端或采纳服务端最新版。');
      } else {
        setSyncPill('online', liveLabel());
        setSaveMsg(serverMode === 'lan'
          ? '已直连主机实时落盘存档，审完可直接通知 Agent 读取存档或导出 JSON。'
          : '已直连本机实时落盘存档，刷新或关闭页面均不丢失。');
      }
      if (hasPendingOps()) pushToServerNow(false);
    } catch (_) {
      serverOnline = false;
      setSyncPill('warn', '实时服务暂未连通（已本机暂存）');
    }
  }

  function saveSnapshot(text, reason) {
    const t = String(text || '');
    if (t.trim().length < 2) return;
    lastSnapshot = { text: t, reason: reason || '上一份输入', ts: nowHm() };
    persistLocalOnly();
    renderRestoreBar();
  }

  function renderRestoreBar() {
    const bar = $('restoreBar');
    if (lastSnapshot && lastSnapshot.text && lastSnapshot.text !== $('comment').value) {
      $('restoreLabel').textContent = `${lastSnapshot.reason}（${lastSnapshot.text.length}字 · ${lastSnapshot.ts}）`;
      bar.classList.add('show');
    } else {
      bar.classList.remove('show');
    }
  }

  function activeDraftCount() {
    return Object.values(drafts).filter(v => v && String(v.text || '').trim().length > 0).length;
  }
  function hasDraftFor(id) {
    const d = drafts[id];
    return !!(d && String(d.text || '').trim().length > 0);
  }

  function recordDraftEdit(key, text, status, quote, explicitBaseRev) {
    if (!key) return;
    const baseRev = Number.isInteger(explicitBaseRev)
      ? explicitBaseRev
      : (dirtyDraftUpserts.has(key) ? dirtyDraftUpserts.get(key).baseRev : currentDraftServerRev(key));
    if (String(text || '').trim().length > 0) {
      drafts[key] = { text: String(text), status: status || DEFAULT_STATUS, quote: quote || '', rev: baseRev };
      dirtyDraftClears.delete(key);
      dirtyDraftUpserts.set(key, {
        text: String(text),
        status: status || DEFAULT_STATUS,
        quote: quote || '',
        baseRev,
        editGen: ++editGenCounter,
      });
    } else {
      clearDraftFor(key, baseRev);
    }
  }

  function clearDraftFor(key, explicitBaseRev) {
    if (!key) return;
    const hadDraft = !!drafts[key] || dirtyDraftUpserts.has(key);
    const baseRev = Number.isInteger(explicitBaseRev)
      ? explicitBaseRev
      : (dirtyDraftUpserts.has(key) ? dirtyDraftUpserts.get(key).baseRev : currentDraftServerRev(key));
    delete drafts[key];
    dirtyDraftUpserts.delete(key);
    if (hadDraft || baseRev > 0) {
      dirtyDraftClears.set(key, { baseRev, editGen: ++editGenCounter });
    }
  }

  function updateDraftMeta() { $('charCount').textContent = $('comment').value.length + ' 字'; renderRestoreBar(); }

  function refreshStats() {
    const voiceCnt = entries.filter(e => e.type === '同期声').length;
    $('counts').textContent = `${entries.length} 条（同期声 ${voiceCnt}）`;
    $('noteCount').textContent = comments.length;
    $('draftCount').textContent = activeDraftCount();
    $('nBlocks').textContent = entries.length;
    $('nVoice').textContent = voiceCnt;
    const formatted = fmtMinSec(totalSeconds);
    $('nTime').textContent = formatted;
    $('navTime').textContent = formatted;
  }

  function navRender() {
    const subTxt = totalSubCount ? ` · ${totalSubCount}小节` : '';
    let html = `<button type="button" class="nav-btn ${active === 'all' ? 'active' : ''}" data-chapter="all"><span class="nav-title">全部章节 · 按顺序</span><span class="nav-meta">${sections.length}大章${subTxt} · 精确总长 ${fmtMinSec(totalSeconds)}</span></button>`;
    for (const s of sections) {
      const secSec = Number(s.exactSeconds) || 0;
      const pct = totalSeconds > 0 ? Math.round((secSec / totalSeconds) * 1000) / 10 : 0;
      const subLines = (s.subSections || [])
        .map(ss => `<div>${esc(ss.id)} · ${fmtMinSec(ss.exactSeconds)}（${ss.count}段）</div>`)
        .join('');
      const subBlock = subLines ? `<div class="nav-subs">${subLines}</div>` : '';
      html += `<button type="button" class="nav-btn ${active === s.id ? 'active' : ''}" data-chapter="${esc(s.id)}"><span class="nav-title">${esc(s.title)}</span><span class="nav-meta">${fmtMinSec(secSec)}（${pct}%）· ${s.excerptCount || 0} 段</span>${subBlock}</button>`;
    }
    $('chapterList').innerHTML = html;
  }

  function render() {
    navRender();
    const query = $('search').value.trim().toLowerCase();
    const only = $('onlyNotes').checked;
    const audio = $('onlyAudio').checked;
    const checkOnly = $('onlyCheck').checked;
    const noun = IS_REF ? '笔记' : '批注';
    let html = '';

    for (const c of sections) {
      if (active !== 'all' && active !== c.id) continue;
      const list = entries
        .filter(e => e.chapter === c.id)
        .filter(e => !audio || e.type === '同期声' || e.type === '解说')
        .filter(e => !only || comments.some(n => n.entryId === e.id) || hasDraftFor(e.id))
        .filter(e => !checkOnly || (e.audioCheck || (e.corrections && e.corrections.length)))
        .filter(e => !query || [e.text, e.rawText, e.id, e.draftBlockId, e.paragraph, e.person, e.source, e.checkNote, e.evidence, e.subTitle]
          .some(x => String(x || '').toLowerCase().includes(query)));
      if (!list.length) continue;

      const cSec = Number(c.exactSeconds) || 0;
      const pct = totalSeconds > 0 ? Math.round((cSec / totalSeconds) * 1000) / 10 : 0;
      html += `<div class="chapter-title"><div class="eyebrow">SECTION ${esc(c.id)} · 精确时长 ${fmtMinSec(cSec)}（占全片 ${pct}%）</div><h2>${esc(c.title)}</h2>${c.desc ? `<p>${esc(c.desc)}</p>` : ''}</div>`;

      let curSub = null;
      for (const e of list) {
        if (e.subId && e.subId !== curSub) {
          curSub = e.subId;
          const ss = subById[curSub];
          const ssMeta = ss ? `${fmtMinSec(ss.exactSeconds)} · ${ss.count} 段` : '';
          html += `<div class="subsec-bar"><span class="subsec-title">${esc(e.subTitle || curSub)}</span><span class="subsec-meta">${esc(ssMeta)}</span></div>`;
        }
        const n = comments.filter(x => x.entryId === e.id).length;
        const hasD = hasDraftFor(e.id);
        const fixBadge = (e.corrections && e.corrections.length)
          ? `<span class="fix-badge">已校字：${esc(e.corrections.join('、'))}</span>` : '';
        const chgBadge = e.changeTag ? `<span class="change-badge">${esc(e.changeTag)}</span>` : '';
        const draftBadge = hasD ? '<span class="draft-badge">有未保存草稿</span>' : '';
        const hasDur = (e.type === '同期声' || e.type === '解说') && typeof e.exactSeconds === 'number';
        const durBadge = hasDur ? `<span class="dur-badge">${e.exactSeconds.toFixed(1)}s</span>` : '';
        const checkBadge = e.audioCheck ? '<span class="need-check">待核听 / 提示</span>' : '';
        const checkBox = e.checkNote ? `<div class="check-box">提示：${esc(e.checkNote)}</div>` : '';
        const metaParts = e.type === '同期声'
          ? [e.person ? `<b>${esc(e.person)}</b>` : '', esc(e.source || ''), esc(e.stamp || ''), esc(e.paragraph || '')].filter(Boolean).join(' · ')
          : esc(e.evidence || (e.type === '解说' ? '解说词' : '编辑提示卡'));
        const original = (e.type === '同期声' && e.fullSourceText)
          ? `<button type="button" class="source-toggle" data-source="${esc(e.id)}">展开 / 收起原始转录上下文（▶为本段未改原识别）</button><div class="original" id="original-${esc(e.id)}">${esc(e.fullSourceText)}</div>`
          : '';

        html += `<article class="entry ${selected === e.id ? 'selected' : ''} ${n ? 'annotated' : ''} ${hasD ? 'has-draft' : ''} ${esc(e.type)}" data-id="${esc(e.id)}"><div class="entry-top"><span class="type ${esc(e.type)}">${esc(e.type)}</span><span class="entry-id">${esc(e.id)}</span>${durBadge}${n ? `<span>${noun} ${n}</span>` : ''}${draftBadge}${chgBadge}${fixBadge}${checkBadge}</div><div class="scripttext">${renderScriptBody(e)}</div>${checkBox}<div class="meta">${metaParts}</div>${original}</article>`;
      }
    }

    $('draft').innerHTML = html || '<div class="empty">当前筛选无内容。可以清除筛选，或切换到全部章节。</div>';
  }

  function selectEntry(id, quote = '') {
    if (!entById[id]) return;
    const prev = selected;
    const curText = $('comment').value;
    const curStatus = $('status').value;

    if (prev === id) {
      if (quote && quote !== selectedQuote) {
        selectedQuote = quote;
        recordDraftEdit(id, curText, curStatus, selectedQuote);
        persist(false);
        panelRender();
      }
      return;
    }

    const prevKey = prev || '__unselected__';
    if (curText.trim()) recordDraftEdit(prevKey, curText, curStatus, selectedQuote);
    else if (prev && hasDraftFor(prev)) clearDraftFor(prev);

    selected = id;
    editingId = null;
    editingBaseRev = 0;
    renderConflictBanner();
    const targetDraft = drafts[id];
    const orphanDraft = drafts['__unselected__'];
    const noun = IS_REF ? '笔记' : '批注';

    if (targetDraft && String(targetDraft.text || '').trim()) {
      $('comment').value = targetDraft.text;
      $('status').value = targetDraft.status || DEFAULT_STATUS;
      selectedQuote = quote || targetDraft.quote || '';
      setSaveMsg(`已自动恢复本段未保存草稿，可直接继续输入或点“保存本条${noun}”。`);
    } else if (!prev && orphanDraft && String(orphanDraft.text || '').trim()) {
      $('comment').value = orphanDraft.text;
      $('status').value = orphanDraft.status || DEFAULT_STATUS;
      selectedQuote = quote || orphanDraft.quote || '';
      recordDraftEdit(id, orphanDraft.text, $('status').value, selectedQuote);
      clearDraftFor('__unselected__');
      setSaveMsg(`已将刚才先输入的草稿自动挂靠到当前段落，点“保存本条${noun}”即可归档。`);
    } else {
      $('comment').value = '';
      $('status').value = DEFAULT_STATUS;
      selectedQuote = quote;
    }
    lastObservedInput = $('comment').value;
    persist(false);
    updateDraftMeta();
    render();
    panelRender();
  }

  function panelRender() {
    const e = entById[selected];
    const noun = IS_REF ? '笔记' : '批注';
    if (!e) {
      $('selectedInfo').textContent = `尚未选择段落（点击左侧任意段落即可查看素材时间码与写${noun}）。`;
      $('notes').innerHTML = '';
      return;
    }
    const d = selectedQuote ? `<div class="selQuote">选中文字：${esc(selectedQuote)}</div>` : '';
    const durPart = typeof e.exactSeconds === 'number' ? `（${e.exactSeconds.toFixed(1)}s）` : '';
    const sub = e.type === '同期声'
      ? `${esc(e.person || '')} · ${esc(e.stamp || '')}${durPart}`
      : `${esc(e.type)}条目${durPart}`;
    const subSecLine = e.subTitle ? `<div class="smalltag">${esc(e.subTitle)}</div>` : '';
    const chTitle = sectionById[e.chapter] ? sectionById[e.chapter].title : e.chapter;
    $('selectedInfo').innerHTML = `<strong>${esc(e.id)} · ${esc(e.type)}</strong><div class="smalltag">${esc(chTitle)}</div>${subSecLine}<div class="smalltag">${sub}</div>${d}`;

    const arr = comments.filter(x => x.entryId === selected);
    $('notes').innerHTML = arr.length
      ? arr.map(n => `<div class="note"><div class="note-head"><span>${esc(n.status)} · ${esc(n.created)}</span><span class="noteActions"><button type="button" data-edit="${esc(n.id)}">编辑</button><button type="button" data-del="${esc(n.id)}">删除</button></span></div>${n.quote ? `<div class="selQuote">${esc(n.quote)}</div>` : ''}<div class="note-text">${esc(n.text)}</div></div>`).join('')
      : `<div class="smalltag">本段尚无${noun}。</div>`;
  }

  function handleCommentInput() {
    const val = $('comment').value;
    if (lastObservedInput.trim().length >= 12 && val.trim().length + 12 <= lastObservedInput.trim().length) {
      saveSnapshot(lastObservedInput, '刚才变动前的输入');
    }
    lastObservedInput = val;
    recordDraftEdit(selected || '__unselected__', val, $('status').value, selectedQuote);
    updateDraftMeta();
    if (!isComposing) persist(false);
    else persistLocalOnly();
  }

  function save() {
    const noun = IS_REF ? '笔记' : '批注';
    if (!selected) { setSaveMsg(`请先点击左侧要添加${noun}的段落。`); return; }
    const v = $('comment').value.trim();
    if (!v) { setSaveMsg(`请先填写${noun}内容。`); return; }
    const now = new Date().toLocaleString('zh-CN', { hour12: false });
    const ts = Date.now();
    if (editingId) {
      const c = comments.find(x => x.id === editingId);
      if (c) {
        const baseRev = dirtyCommentUpserts.has(c.id)
          ? dirtyCommentUpserts.get(c.id).baseRev
          : (editingBaseRev || currentCommentServerRev(c.id));
        c.status = $('status').value;
        c.text = v;
        c.quote = selectedQuote;
        c.updated = now;
        c.updatedTs = ts;
        dirtyCommentUpserts.set(c.id, { op: { ...c }, baseRev, editGen: ++editGenCounter });
      }
    } else {
      const newObj = {
        id: 'note-' + ts + '-' + Math.random().toString(36).slice(2, 7),
        entryId: selected,
        quote: selectedQuote,
        status: $('status').value,
        text: v,
        created: now,
        createdTs: ts,
        updatedTs: ts,
      };
      comments.push(newObj);
      dirtyCommentUpserts.set(newObj.id, { op: { ...newObj }, baseRev: 0, editGen: ++editGenCounter });
    }
    clearDraftFor(selected);
    selectedQuote = '';
    editingId = null;
    editingBaseRev = 0;
    renderConflictBanner();
    $('comment').value = '';
    lastObservedInput = '';
    persist(true);
    updateDraftMeta();
    setSaveMsg(apiUrl ? '已提交保存，等待实时存档确认…' : '已保存到本机浏览器！');
    render();
    panelRender();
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
      comments: comments.map(n => {
        const e = entById[n.entryId] || {};
        const ch = sectionById[e.chapter];
        return {
          ...n,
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

  function download(name, txt, type) {
    const blob = new Blob([txt], { type });
    const u = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = u;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(u), 1000);
  }

  function warnIfPendingDrafts() {
    const cnt = activeDraftCount();
    const cfCnt = unresolvedConflicts.length;
    const noun = IS_REF ? '笔记' : '批注';
    if (cfCnt > 0) {
      if (!confirm(`检测到还有 ${cfCnt} 项未处理的编辑冲突（见顶部提示条）。导出文件只包含当前已确认的${noun}。\n\n点击“确定”继续导出，点击“取消”先回去处理冲突。`)) {
        return false;
      }
    }
    if (cnt > 0) {
      return confirm(`检测到还有 ${cnt} 段“未点保存”的草稿。导出文件只包含已保存的${noun}。\n\n点击“确定”继续导出，点击“取消”先回去点保存。`);
    }
    return true;
  }

  function reportMd() {
    const noun = IS_REF ? '剪辑对照笔记' : '审阅批注';
    const out = [`# ${DATA.title || '成稿'} · ${DATA.version || ''} ${noun}`, '', `绑定版本：${DATA.package_id}`, ''];
    for (let i = 0; i < comments.length; i += 1) {
      const n = comments[i];
      const e = entById[n.entryId] || {};
      const ch = sectionById[e.chapter];
      out.push(
        `## ${i + 1}. ${ch ? ch.title : ''} · ${n.entryId} · ${e.type || ''} ${e.paragraph || ''}`,
        '',
        e.subTitle ? `- 所属小节：${e.subTitle}` : null,
        `- 类型：${n.status}`,
        e.draftBlockId ? `- 绑定段落：${e.draftBlockId}（${e.source || ''} ${e.stamp || ''}）` : null,
        `- 对应内容：\n${e.text || ''}`,
        n.quote ? `- 选中文字：${n.quote}` : null,
        `- 意见：${n.text}`,
        ''
      );
    }
    return out.filter(x => x !== null).join('\n');
  }

  function draftMd() {
    const out = [
      `# ${DATA.title || '成稿'}｜${DATA.version || ''}`,
      '',
      `绑定版本：${DATA.package_id}`,
      `精确总长：${fmtMinSec(totalSeconds)}`,
      '',
      '说明：展示层逐句前置发言人并标注校字与待核听提示；底层粗剪转录与剪点原封未改。',
      '',
    ];
    for (const c of sections) {
      out.push(`## ${c.title}（${fmtMinSec(c.exactSeconds)}）`, '', c.desc || '', '');
      let curSub = null;
      for (const e of entries.filter(x => x.chapter === c.id)) {
        if (e.subId && e.subId !== curSub) {
          curSub = e.subId;
          out.push(`### 【${e.subTitle || curSub}】`, '');
        }
        const durTag = typeof e.exactSeconds === 'number' ? ` · ${e.exactSeconds.toFixed(1)}s` : '';
        out.push(`#### ${e.id} · ${e.type}${e.person ? ' · ' + e.person : ''}${durTag}`, '', e.text || '', '');
        if (e.source) out.push(`素材：${e.source}（${e.stamp || ''} · ${e.paragraph || ''}）`, '');
        else if (e.evidence) out.push(e.evidence, '');
      }
    }
    return out.join('\n');
  }

  const stem = safeFileStem(DATA.title);
  const exportNoun = IS_REF ? '剪辑笔记' : '批注';

  $('chapterList').addEventListener('click', ev => {
    const b = ev.target.closest('[data-chapter]');
    if (b) { active = b.dataset.chapter; render(); window.scrollTo({ top: 0, behavior: 'smooth' }); }
  });

  $('draft').addEventListener('click', ev => {
    const t = ev.target.closest('[data-source]');
    if (t) {
      ev.stopPropagation();
      const d = $('original-' + t.dataset.source);
      if (d) d.classList.toggle('show');
      return;
    }
    const e = ev.target.closest('.entry');
    if (!e) return;
    const q = window.getSelection()?.toString().trim() || '';
    if (q && e.contains(window.getSelection()?.anchorNode)) selectEntry(e.dataset.id, q);
    else selectEntry(e.dataset.id);
  });

  $('comment').addEventListener('compositionstart', () => { isComposing = true; });
  $('comment').addEventListener('compositionend', () => { isComposing = false; handleCommentInput(); });
  $('comment').addEventListener('input', handleCommentInput);
  $('comment').addEventListener('change', handleCommentInput);
  $('comment').addEventListener('blur', () => { if ($('comment').value.trim()) persist(true); });
  $('comment').addEventListener('keydown', ev => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter') { ev.preventDefault(); save(); }
  });
  $('status').addEventListener('change', () => {
    if ($('comment').value.trim()) {
      recordDraftEdit(selected || '__unselected__', $('comment').value, $('status').value, selectedQuote);
      persist(false);
    }
  });

  if ($('conflictKeepLocal')) {
    $('conflictKeepLocal').addEventListener('click', () => {
      const cf = getActiveConflict();
      if (!cf) return;
      removeConflictByKey(cf.key);
      renderConflictBanner();
      if (cf.kind === 'comment' && cf.commentId && cf.localComment) {
        const localObj = { ...cf.localComment };
        const idx = comments.findIndex(x => x.id === cf.commentId);
        if (idx >= 0) comments[idx] = localObj;
        else comments.push(localObj);
        dirtyCommentUpserts.set(cf.commentId, {
          op: localObj,
          baseRev: cf.server_rev,
          editGen: ++editGenCounter,
        });
        persist(true);
        render();
        panelRender();
        return;
      }
      if (cf.action === 'clear' || !cf.localDraft) {
        clearDraftFor(cf.entryId, cf.server_rev);
        if ((selected || '__unselected__') === cf.entryId) {
          $('comment').value = '';
          lastObservedInput = '';
        }
      } else {
        const localText = cf.localDraft.text;
        const localStatus = cf.localDraft.status || DEFAULT_STATUS;
        const localQuote = cf.localDraft.quote || '';
        recordDraftEdit(cf.entryId, localText, localStatus, localQuote, cf.server_rev);
        if ((selected || '__unselected__') === cf.entryId) {
          $('comment').value = localText;
          $('status').value = localStatus;
          lastObservedInput = localText;
        }
      }
      persist(true);
      updateDraftMeta();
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
          // Tombstone always wins: never resurrect an already-deleted comment.
          comments = comments.filter(x => x.id !== cf.commentId);
        } else {
          const idx = comments.findIndex(x => x.id === cf.commentId);
          const existing = idx >= 0 ? comments[idx] : null;
          const existingRev = existing && Number.isInteger(existing.rev) ? existing.rev : 0;
          const cfRev = cf.server_value && Number.isInteger(cf.server_value.rev) ? cf.server_value.rev : (cf.server_rev || 0);
          if (cf.server_value && (!existing || cfRev >= existingRev)) {
            if (idx >= 0) comments[idx] = { ...cf.server_value };
            else comments.push({ ...cf.server_value });
          }
        }
        if (editingId === cf.commentId) {
          editingId = null;
          editingBaseRev = 0;
        }
      } else {
        dirtyDraftUpserts.delete(cf.entryId);
        dirtyDraftClears.delete(cf.entryId);
        const curRev = currentDraftServerRev(cf.entryId);
        const cfRev = Number.isInteger(cf.server_rev) ? cf.server_rev : 0;
        if (cfRev >= curRev) {
          if (cf.server_value && cf.server_value.text) drafts[cf.entryId] = { ...cf.server_value };
          else delete drafts[cf.entryId];
        }
        if ((selected || '__unselected__') === cf.entryId) {
          const latestDraft = drafts[cf.entryId];
          const txt = latestDraft && latestDraft.text ? latestDraft.text : '';
          $('comment').value = txt;
          lastObservedInput = txt;
          if (latestDraft && latestDraft.status) $('status').value = latestDraft.status;
        }
      }
      persistLocalOnly();
      if (!unresolvedConflicts.length && serverOnline) {
        setSyncPill('online', liveLabel());
        $('draftSaveStatus').textContent = `已采纳服务端最新版 ${nowHm()}`;
      }
      updateDraftMeta();
      render();
      panelRender();
    });
  }

  $('save').addEventListener('click', save);
  $('cancelEdit').addEventListener('click', () => {
    const cur = $('comment').value;
    if (cur.trim().length >= 15 && !confirm(`当前输入框还有 ${cur.trim().length} 字未保存，确定清空吗？（清空后仍可点上方“恢复内容”找回）`)) return;
    if (cur.trim()) saveSnapshot(cur, '刚才清空的内容');
    editingId = null;
    editingBaseRev = 0;
    selectedQuote = '';
    renderConflictBanner();
    $('comment').value = '';
    $('status').value = DEFAULT_STATUS;
    lastObservedInput = '';
    clearDraftFor(selected || '__unselected__');
    persist(true);
    updateDraftMeta();
    render();
    panelRender();
  });

  $('restoreBtn').addEventListener('click', () => {
    if (!lastSnapshot || !lastSnapshot.text) return;
    $('comment').value = lastSnapshot.text;
    lastObservedInput = lastSnapshot.text;
    recordDraftEdit(selected || '__unselected__', lastSnapshot.text, $('status').value, selectedQuote);
    persist(false);
    updateDraftMeta();
    $('comment').focus();
    setSaveMsg('已恢复刚才的内容，确认无误后请点保存。');
  });

  $('notes').addEventListener('click', ev => {
    const ed = ev.target.closest('[data-edit]');
    const dl = ev.target.closest('[data-del]');
    if (ed) {
      const n = comments.find(x => x.id === ed.dataset.edit);
      if (!n) return;
      editingId = n.id;
      editingBaseRev = currentCommentServerRev(n.id);
      selectedQuote = n.quote || '';
      $('status').value = n.status || DEFAULT_STATUS;
      $('comment').value = n.text;
      lastObservedInput = n.text;
      updateDraftMeta();
      panelRender();
      $('comment').focus();
    }
    if (dl) {
      if (!confirm('确定删除这一条吗？')) return;
      const id = dl.dataset.del;
      comments = comments.filter(x => x.id !== id);
      if (!deletedIds.includes(id)) deletedIds.push(id);
      dirtyCommentUpserts.delete(id);
      dirtyCommentDeletes.add(id);
      removeConflictsMatching(x => x && x.kind === 'comment' && x.commentId === id);
      renderConflictBanner();
      persist(true);
      render();
      panelRender();
    }
  });

  $('copyMd').addEventListener('click', async () => {
    if (!warnIfPendingDrafts()) return;
    const txt = reportMd();
    try {
      await navigator.clipboard.writeText(txt);
      setSaveMsg(`已复制全部 ${comments.length} 条（Markdown）到剪贴板！`);
    } catch (_) {
      const ta = document.createElement('textarea');
      ta.value = txt;
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand('copy');
        setSaveMsg(`已复制全部 ${comments.length} 条到剪贴板！`);
      } catch (err) {
        alert('自动复制受限，请改用“导出 JSON / Markdown”。');
      }
      ta.remove();
    }
  });

  $('exportMd').addEventListener('click', () => {
    if (!warnIfPendingDrafts()) return;
    download(`${stem}_${exportNoun}.md`, reportMd(), 'text/markdown;charset=utf-8');
  });

  $('exportJson').addEventListener('click', () => {
    if (!warnIfPendingDrafts()) return;
    download(`${stem}_${exportNoun}.json`, JSON.stringify(getReport(), null, 2), 'application/json;charset=utf-8');
  });

  $('downloadDraft').addEventListener('click', () => {
    download(`${stem}_完整文字稿.md`, draftMd(), 'text/markdown;charset=utf-8');
  });

  $('importBtn').addEventListener('click', () => $('fileImport').click());
  $('fileImport').addEventListener('change', async ev => {
    const f = ev.target.files[0];
    if (!f) return;
    try {
      const o = JSON.parse(await f.text());
      if (o.package_id !== DATA.package_id) throw Error('文件绑定版本与当前稿本不一致，拒绝跨版本导入');
      if (!Array.isArray(o.comments)) throw Error('缺少 comments 数组');
      const valid = o.comments
        .filter(n => entById[n.entryId] && typeof n.text === 'string')
        .map(n => ({
          id: n.id || ('import-' + Math.random().toString(36).slice(2)),
          entryId: n.entryId,
          status: n.status || DEFAULT_STATUS,
          quote: n.quote || '',
          text: n.text,
          created: n.created || '导入',
          createdTs: n.createdTs || Date.now(),
          updatedTs: n.updatedTs || Date.now(),
        }));
      if (!confirm(`检测到 ${valid.length} 条有效记录。导入将合并到现有的 ${comments.length} 条中，确定？`)) return;
      const ids = new Set(comments.map(x => x.id));
      for (const item of valid) {
        if (!ids.has(item.id)) {
          comments.push(item);
          dirtyCommentUpserts.set(item.id, { op: { ...item }, baseRev: 0, editGen: ++editGenCounter });
        }
      }
      deletedIds = deletedIds.filter(id => !valid.some(v => v.id === id));
      persist(true);
      render();
      panelRender();
      alert('导入完成！');
    } catch (e) {
      alert('导入失败：' + e.message);
    }
    ev.target.value = '';
  });

  $('search').addEventListener('input', render);
  $('onlyNotes').addEventListener('change', render);
  $('onlyAudio').addEventListener('change', render);
  $('onlyCheck').addEventListener('change', render);
  $('resetFilter').addEventListener('click', () => {
    active = 'all';
    $('search').value = '';
    $('onlyNotes').checked = false;
    $('onlyAudio').checked = false;
    $('onlyCheck').checked = false;
    render();
  });

  window.addEventListener('focus', () => {
    if (apiUrl) pullFromServerNow();
  });
  window.addEventListener('visibilitychange', () => {
    if (!apiUrl) return;
    if (document.visibilityState === 'hidden') pushToServerNow(true);
    else if (document.visibilityState === 'visible') pullFromServerNow();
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
  setInterval(() => {
    if (unresolvedConflicts.length > 0 || hasPendingOps()) {
      persistLocalOnly();
    }
  }, 5000);

  initChrome();
  loadLocal();
  if (drafts['__unselected__'] && drafts['__unselected__'].text) {
    $('comment').value = drafts['__unselected__'].text;
    $('status').value = drafts['__unselected__'].status || DEFAULT_STATUS;
    lastObservedInput = $('comment').value;
  }
  refreshStats();
  updateDraftMeta();
  renderConflictBanner();
  render();
  panelRender();
  detectAndSyncServerOnBoot();
})();
