(() => {
  'use strict';
  const key = id => 'ac8.arrangements.v1.' + id;
  const identityPattern=/^(0|[1-9]\d*)(?:\.[0-9a-f]{64})?$/;
  const stored=id=>JSON.parse(localStorage.getItem(key(id))) || {last:'default',items:[]};
  function collect(catalog, playlist) {
    const arrangements = {};
    // Include editions absent from this installation, so a backup survives rollback.
    for (let i=0;i<localStorage.length;i++) {
      const name=localStorage.key(i);
      if (!name?.startsWith(key(''))) continue;
      const id=name.slice(key('').length);
      if (identityPattern.test(id) && stored(id).items?.length) arrangements[id]=stored(id).items;
    }
    for (const song of catalog) {
      if (!song.defaultPlan) continue;
      const items = Arrangements.plans(song).filter(p => p.id !== 'default');
      if (items.length) arrangements[Arrangements.identity(song)] = items;
    }
    return {format:'ac8-library-settings', version:2, arrangements,
      playlist:{items:playlist.items, mode:playlist.mode}};
  }
  function mergeItems(local, incoming) {
    // Existing local-only rows keep their relative order. Shared rows follow the source order.
    const ids = new Set(incoming.map(row => row.id));
    const overlap = local.filter(row => ids.has(row.id)).length;
    if (!overlap) return [...local, ...incoming];
    let cursor = 0, slots = overlap;
    return local.flatMap(row => {
      if (!ids.has(row.id)) return [row];
      if (--slots === 0) return incoming.slice(cursor);
      return [incoming[cursor++]];
    });
  }
  function restore(file, catalog, playlist) {
    if (file?.format !== 'ac8-library-settings' || ![1,2].includes(file.version) ||
        !file.arrangements || typeof file.arrangements !== 'object' || Array.isArray(file.arrangements) ||
        !Array.isArray(file.playlist?.items) || !Object.hasOwn(Playlist.modes,file.playlist.mode))
      throw Error('请选择 AC8 播放器导出的 JSON 文件');
    const songs = new Map(catalog.filter(s=>s.available!==false).map(s=>[Arrangements.identity(s),s]));
    const changes = new Map(), known = new Map();
    for (const [sid, incoming] of Object.entries(file.arrangements)) {
      const song = songs.get(sid);
      if (!identityPattern.test(sid) || (song && !song.defaultPlan) || !Array.isArray(incoming))
        throw Error('备份中的互动曲目标识无效');
      const saved=stored(sid);
      const existing = song?Arrangements.plans(song).filter(p=>p.id!=='default'):saved.items;
      const items = new Map(existing.map(p=>[p.id,p])), seen = new Set();
      for (const p of incoming) {
        if (!p || typeof p.id!=='string' || !/^[a-zA-Z0-9_-]{1,80}$/.test(p.id) || ['free','default'].includes(p.id) ||
            seen.has(p.id) || typeof p.name!=='string' || !p.name.trim() || !Array.isArray(p.steps) ||
            !p.steps.length || p.steps.length>512)
          throw Error('备份中的编排名称或 ID 无效');
        if (song) Arrangements.validate(song,p);
        seen.add(p.id); items.set(p.id,p);
      }
      known.set(sid,items);
      const last = song?Arrangements.saved(song)?.id ?? 'default':saved.last;
      changes.set(key(sid),JSON.stringify({last,items:[...items.values()]}));
    }
    const seen = new Set();
    for (const row of file.playlist.items) {
      if (!Number.isSafeInteger(row?.songId) || row.songId<0 || typeof row.id!=='string' || !row.id || seen.has(row.id) ||
          (row.songTitle!=null && typeof row.songTitle!=='string') || (row.planName!=null && typeof row.planName!=='string') ||
          (row.edition!=null && (typeof row.edition!=='string' || row.edition!=='' && !/^[0-9a-f]{64}$/.test(row.edition))) ||
          (row.planId!==null && typeof row.planId!=='string')) throw Error('播放列表条目无效');
      const sid=Arrangements.identity({id:row.songId,edition:row.edition});
      const song=songs.get(sid);
      if (song && (song.defaultPlan ? row.planId!=='default' &&
          !(known.get(sid)?.has(row.planId) || Arrangements.plans(song).some(p=>p.id===row.planId))
          : row.planId!==null)) throw Error('播放列表条目或引用的编排无效');
      seen.add(row.id);
    }
    const items = mergeItems(playlist.items,file.playlist.items);
    changes.set('ac8.playlist.v1',JSON.stringify({items,mode:file.playlist.mode}));
    const previous = new Map();
    try {
      for (const [k,v] of changes) {
        const before=localStorage.getItem(k);
        localStorage.setItem(k,v); previous.set(k,before);
      }
    } catch (e) {
      for (const [k,v] of previous) v===null ? localStorage.removeItem(k) : localStorage.setItem(k,v);
      throw e;
    }
    playlist.items=items; playlist.mode=file.playlist.mode; playlist.played.clear();
    Arrangements.reload();
    playlist.refreshPlayable();
  }
  window.ConfigBackup={collect,restore};
})();
