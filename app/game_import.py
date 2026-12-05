"""Locate the installed game and build a verified audio library beside the player."""
import ctypes
from ctypes import wintypes
import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
import msvcrt
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import winreg

from import_cockpit import ENGINES, MIXES, render_cue
import pak_probe
from song_identity import song_fingerprints

BLOCK=65536
NO_MATCH='在这些资源包里没有匹配到曲库音源。请检查所选游戏目录或使用已提取的曲库。'


@dataclass(frozen=True)
class PakLayout:
    source: Path | None
    spec: dict
    native: dict
    timings: dict
    pending: bool = False
    missing: tuple = ()
    game_version: str = ''
    songs: dict | None = None


def pak_directory(path,archives):
    if not str(path).strip():return None
    root=Path(str(path).strip().strip('"')).expanduser()
    for folder in (root/'Game/Content/Paks',root/'Content/Paks',root/'Paks',root):
        if any((folder/name).is_file() for name in archives) or next(folder.glob('*.pak'),None):return folder
    return None


def find_game(archives):
    roots=[]
    for hive,key,field in [(winreg.HKEY_CURRENT_USER,r'Software\Valve\Steam','SteamPath'),
                           (winreg.HKEY_LOCAL_MACHINE,r'SOFTWARE\WOW6432Node\Valve\Steam','InstallPath')]:
        try:
            with winreg.OpenKey(hive,key) as k:roots.append(Path(winreg.QueryValueEx(k,field)[0]))
        except OSError:pass
    roots.append(Path(os.environ.get('ProgramFiles(x86)',r'C:\Program Files (x86)'))/'Steam')
    libraries=list(roots)
    for root in set(roots):
        vdf=root/'steamapps/libraryfolders.vdf'
        if vdf.is_file():
            libraries.extend(Path(v.replace('\\\\','\\')) for v in re.findall(
                r'"path"\s*"([^"]+)"',vdf.read_text(encoding='utf-8-sig',errors='replace')))
    for library in dict.fromkeys(libraries):
        apps=library/'steamapps'
        acf=apps/'appmanifest_2288340.acf'
        name='ACE COMBAT 8'
        if acf.is_file():
            match=re.search(r'"installdir"\s*"([^"]+)"',acf.read_text(encoding='utf8',errors='replace'))
            if match:name=match[1]
        game=apps/'common'/name
        if pak_directory(game,archives):return str(game)
    return ''


def choose_folder():
    shell=ctypes.windll.shell32;ole=ctypes.windll.ole32
    class BrowseInfo(ctypes.Structure):
        _fields_=[('hwndOwner',wintypes.HWND),('pidlRoot',ctypes.c_void_p),
                  ('pszDisplayName',wintypes.LPWSTR),('lpszTitle',wintypes.LPCWSTR),
                  ('ulFlags',wintypes.UINT),('lpfn',ctypes.c_void_p),
                  ('lParam',wintypes.LPARAM),('iImage',ctypes.c_int)]
    shell.SHBrowseForFolderW.argtypes=[ctypes.POINTER(BrowseInfo)]
    shell.SHBrowseForFolderW.restype=ctypes.c_void_p
    shell.SHGetPathFromIDListW.argtypes=[ctypes.c_void_p,wintypes.LPWSTR]
    ole.CoTaskMemFree.argtypes=[ctypes.c_void_p]
    display=ctypes.create_unicode_buffer(260);path=ctypes.create_unicode_buffer(260)
    ctypes.windll.user32.GetForegroundWindow.restype=wintypes.HWND
    info=BrowseInfo(ctypes.windll.user32.GetForegroundWindow(),None,ctypes.cast(display,wintypes.LPWSTR),
                    '选择 ACE COMBAT 8 游戏安装目录',0x41,None,0,0)
    hr=ole.OleInitialize(None)
    try:
        item=shell.SHBrowseForFolderW(ctypes.byref(info))
        if not item:return ''
        try:return path.value if shell.SHGetPathFromIDListW(item,path) else ''
        finally:ole.CoTaskMemFree(item)
    finally:
        if hr>=0:ole.OleUninitialize()


def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def extract(source,entry,dest,codec):
    if entry.get('stored'):
        sha=hashlib.sha256()
        with (source/entry['pak']).open('rb') as src,dest.open('wb') as out:
            src.seek(entry['at'])
            remaining=entry['size']
            while remaining:
                chunk=src.read(min(remaining,1024**2))
                if not chunk:break
                out.write(chunk);sha.update(chunk);remaining-=len(chunk)
        if remaining or sha.hexdigest()!=entry['sha256']:raise ValueError('游戏音源校验失败，请检查游戏文件完整性。')
        return
    lengths=entry['blocks']
    with (source/entry['pak']).open('rb') as f:
        f.seek(entry['at']);packed=f.read(sum(lengths))
    if hashlib.sha256(packed).hexdigest()!=entry['packed']:
        raise ValueError(f"音频数据校验失败（{entry['pak']}）。请确认游戏已完成更新，再重新打开播放器。")
    cursor=0;remaining=entry['size'];sha=hashlib.sha256()
    with dest.open('wb') as f:
        for index,length in enumerate(lengths):
            size=entry['last'] if index==len(lengths)-1 else entry.get('blockSize',BLOCK)
            block=pak_probe.decode_block(codec,packed[cursor:cursor+length],size)
            cursor+=length
            if index==0:block=block[entry['trim']:]
            block=block[:remaining];f.write(block);sha.update(block);remaining-=len(block)
    if remaining or sha.hexdigest()!=entry['sha256']:raise ValueError('游戏音源校验失败，请检查游戏文件完整性。')


class LibraryImport:
    def __init__(self,base,cache_root=None):
        self.base=base
        raw=(base/'library/import.json').read_bytes()
        self.base_spec=json.loads(raw)
        self.version=self.base_spec.get('cacheVersion') or hashlib.sha256(raw).hexdigest()
        self.base_native=json.loads((base/'library/native.json').read_bytes())
        self.profiles=json.loads((base/'library/pak-layouts.json').read_bytes())
        catalogs={'music':self.base_spec['music'],'effects':self.base_spec['effects'],'native':self.base_native}
        self.variants={group+'/'+key:[entry] for group,items in catalogs.items() for key,entry in items.items()}
        self.editions={}
        for archives in self.profiles.values():
            for profile in archives.values():
                for key,change in profile.get('music',{}).items():
                    recipe=change['recipe']
                    self.editions.setdefault(key,{})[recipe['sha256']]=change
                    self.variants['music/'+key].append(recipe)
        self.legacy_songs=json.loads((base/'library/legacy-song-ids.json').read_bytes())
        catalog=hashlib.sha256(raw)
        for name in ('native.json','pak-layouts.json','score.json'):catalog.update((base/'library'/name).read_bytes())
        self.catalog_id=catalog.hexdigest()
        self.archives={entry['pak'] for entry in self.base_spec['music'].values()}
        self.cache=(cache_root or base/'audio')/self.version[:16]
        self.index_dir=(cache_root.parent if cache_root else base)/'indexes'
        self.roots=(self.cache,base/'library')
        self.config_file=self.cache.parent/'settings.json'
        self.verified={}
        self.lock=threading.RLock()
        self.cancel=threading.Event()
        self.thread=None
        self.revision=0
        try:
            config=json.loads(self.config_file.read_bytes())
            game=config['game']
        except (OSError,KeyError,ValueError):
            config={}
            try:previous_game=json.loads((self.cache/'complete.json').read_bytes())['game']
            except (OSError,KeyError,ValueError):previous_game=''
            game=previous_game if pak_directory(previous_game,self.archives) else find_game(self.archives)
        self.layout=self.resolve_layout(pak_directory(game,self.archives))
        self.config=dict(game=game,extract=config.get('extract',False),native=config.get('native',False))
        empty=self.empty_index(self.layout)
        ready=not self.layout.pending and not empty and (self.has_cache() or bool(config and self.source))
        self.path=self.cache if ready else None
        self.state=dict(phase='ready' if ready else 'error' if empty else 'missing',message=NO_MATCH if empty else '',done=0,total=0,
                        bytes=sum(e['size'] for e in self.spec['music'].values())+sum(self.spec['cues'].values()),
                        nativeBytes=sum(e['size'] for e in self.native.values()),cache=str(self.cache),
                        warning=self.warning(self.layout))
        if self.layout.pending and config:self.start(game,self.config['extract'],self.config['native'])

    @property
    def source(self):return self.layout.source

    @property
    def spec(self):return self.layout.spec

    @property
    def native(self):return self.layout.native

    def resolve_layout(self,source,discover=False):
        groups={group:self.base_spec[group].copy() for group in ('music','effects')}
        groups['native']=self.base_native.copy()
        identities=pak_probe.archive_ids(source)
        timings={}
        missing=()
        found=None
        write=False
        header=None
        if source:
            header=pak_probe.index_header(source,self.catalog_id,identities)
            index_file=pak_probe.cache_path(self.index_dir,header)
            found=pak_probe.read_index(index_file,header,self.variants)
            if found is None:
                if not discover:
                    native=groups.pop('native')
                    return PakLayout(source,{**self.base_spec,**groups},native,{},pending=True,
                                     game_version=header['gameVersion'])
                def progress(name,done,total):
                    self.update(done=done,total=total,message=f"正在探查 {header['gameVersion']} · {name}　已匹配 {done} / {total} 个音源")
                names=sorted(identities,key=lambda name:(not name.lower().endswith('_p.pak'),name not in self.archives,name))
                with self.codec() as codec:
                    found=pak_probe.probe(source,names,self.variants,codec,progress,self.cancel)
                if pak_probe.index_header(source,self.catalog_id,pak_probe.archive_ids(source))!=header:
                    raise ValueError('游戏正在更新，请在更新完成后重试。')
                write=True
            timings,missing=self.apply_probe(groups,found)
        else:
            for key,changes in self.editions.items():
                for change in changes.values():
                    recipe=change['recipe']
                    if self.cached(Path('wem')/(key+'.wem'),recipe['size'],recipe['sha256']):
                        groups['music'][key]=recipe
                        timings[change['segment']]=change['timing']
                        break
            for group,folder in [('music','wem'),('native','native')]:
                for key,entry in groups[group].items():
                    if not self.cached(Path(folder)/(key+'.wem'),entry['size']):
                        groups[group][key]={**entry,'unavailable':True}
        native=groups.pop('native')
        spec={**self.base_spec,**groups}
        score=self.read_score(timings)
        songs=song_fingerprints(score,spec['music'],native)
        if write:pak_probe.write_index(index_file,header,found,songs)
        return PakLayout(source,spec,native,timings,missing=missing,
                         game_version=header['gameVersion'] if header else '',songs=songs)

    def apply_probe(self,groups,found):
        timings={}
        missing=[]
        for group,entries in groups.items():
            for key,original in entries.items():
                label=group+'/'+key
                recipe=found.get(label)
                changes=self.editions.get(key,{}) if group=='music' else {}
                if recipe is None:
                    missing.append(label)
                    if changes:
                        relative=Path('wem')/(key+'.wem')
                        original=next((v for v in reversed(self.variants[label])
                                       if self.cached(relative,v['size'],v['sha256'])),original)
                    folder={'music':'wem','native':'native'}.get(group)
                    cached=folder and self.cached(Path(folder)/(key+'.wem'),original['size'],original['sha256'])
                    recipe={**original,'unavailable':True,'cachedAudio':bool(cached)}
                entries[key]={**original,**recipe}
                change=changes.get(recipe['sha256'])
                if change:timings[change['segment']]=change['timing']
        return timings,tuple(missing)

    @staticmethod
    def warning(layout):
        if not layout.missing:return ''
        return f'有 {len(layout.missing)} 个音源未在此版本中匹配。已匹配的音源和已有的提取文件仍可使用。'

    def score(self,layout=None):
        return self.read_score((layout or self.layout).timings)

    def read_score(self,timings):
        data=json.loads((self.base/'library/score.json').read_bytes())
        for sid,timing in timings.items():
            segment=data['segments'][sid]
            segment.update(timing)
            segment['lanes'][0]['clips'][0]['end']=timing['length']
        return data

    def has_cache(self):
        return any(next((root/folder).glob(pattern),None) for root in self.roots
                   for folder,pattern in [('wem','*.wem'),('native','*.wem'),('cockpit','*.wav')])

    def empty_index(self,layout):
        return bool(layout.source and not layout.pending and len(layout.missing)==len(self.variants) and not self.has_cache())

    def status(self):
        with self.lock:return {**self.config,**self.state,'configured':self.path is not None,'gameVersion':self.layout.game_version}

    def update(self,**values):
        with self.lock:self.state.update(values)

    def cached(self,relative,size,sha=None):
        for root in self.roots:
            path=root/relative
            try:
                stat=path.stat()
                if stat.st_size!=size:continue
                stamp=(stat.st_size,stat.st_mtime_ns,sha)
                if sha and self.verified.get(path)!=stamp:
                    if digest(path)!=sha:continue
                    self.verified[path]=stamp
                return path
            except FileNotFoundError:continue
        return None

    @contextmanager
    def codec(self):
        with subprocess.Popen([sys.executable,'-B',self.base/'decoder/unpack_blocks.py'],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as proc:
            try:yield proc
            finally:proc.stdin.close()

    def unpack(self,source,entry,dest,codec,label):
        if entry.get('unavailable'):raise ValueError(f'在当前游戏版本中未匹配到音源 {label}，可能已替换或移除。')
        if source is None or not (source/entry['pak']).is_file():
            raise ValueError(f'缺少音频 {label}。请在右上角设置里选择游戏目录，或放回已提取的素材。')
        extract(source,entry,dest,codec)

    @contextmanager
    def music(self,key,scratch,layout=None):
        layout=layout or self.layout
        native=key.startswith('native-')
        name=key.removeprefix('native-') if native else key
        entry=(layout.native if native else layout.spec['music'])[name]
        relative=Path('native' if native else 'wem')/(name+'.wem')
        cached=self.cached(relative,entry['size'],entry['sha256'])
        if cached:
            yield cached
            return
        temp=scratch/(key+'.wem')
        try:
            with self.codec() as codec:self.unpack(layout.source,entry,temp,codec,name)
            yield temp
        finally:temp.unlink(missing_ok=True)

    def cue(self,name,scratch,layout,codec):
        size=layout.spec['cues'][name]
        relative=Path('cockpit')/(name+'.wav')
        cached=self.cached(relative,size)
        if cached:return cached
        keys=[ENGINES[name]] if name in ENGINES else [layer[0] for layer in MIXES[name]]
        for key in keys:
            dest=scratch/(str(key)+'.wem')
            if not dest.exists():self.unpack(layout.source,layout.spec['effects'][str(key)],dest,codec,name)
        dest=scratch/(name+'.wav')
        render_cue(name,self.base/'decoder/vgmstream-cli.exe',scratch,dest)
        if dest.stat().st_size!=size:raise ValueError('音效校验失败：'+name)
        return dest

    @contextmanager
    def cockpit(self):
        layout=self.layout
        with tempfile.TemporaryDirectory(prefix='AC8-SE-') as tmp,self.codec() as codec:
            scratch=Path(tmp)
            yield lambda name:self.cue(name,scratch,layout,codec)

    def commit(self,config,layout):
        self.config_file.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.config_file.parent,delete=False) as tmp:
            path=Path(tmp.name)
        try:
            path.write_text(json.dumps(config,ensure_ascii=False),encoding='utf8')
            path.replace(self.config_file)
        finally:path.unlink(missing_ok=True)
        with self.lock:
            self.config=config
            self.layout=layout
            self.path=self.cache
            self.revision+=1
            self.update(phase='ready',message='',done=self.state['total'],warning=self.warning(layout),
                        bytes=sum(e['size'] for e in layout.spec['music'].values())+sum(layout.spec['cues'].values()))

    def start(self,game,persist=False,native=False):
        with self.lock:
            if self.thread and self.thread.is_alive():return self.status()
            self.cancel.clear()
            game=game.strip()
            source=pak_directory(game,self.archives)
            config=dict(game=game,extract=bool(persist),native=bool(persist and native))
            if source is None and (not self.has_cache() or (game and game!=self.config['game'])):
                self.update(phase='error',message='没有找到游戏资源包。请选择游戏目录，或使用已提取的音频。')
                return self.status()
            layout=self.resolve_layout(source)
            if self.empty_index(layout):
                self.update(phase='error',message=NO_MATCH)
                return self.status()
            if persist or layout.pending:
                self.update(phase='running',done=0,total=0,warning='',
                            message='正在探查新版游戏资源包' if layout.pending else '正在检查已提取的素材')
                self.thread=threading.Thread(target=self.run,args=(config,layout),daemon=True)
                self.thread.start()
            else:self.commit(config,layout)
            return self.status()

    def run(self,config,layout):
        try:
            if layout.pending:layout=self.resolve_layout(layout.source,discover=True)
            if self.empty_index(layout):raise ValueError(NO_MATCH)
            if not config['extract']:
                self.commit(config,layout)
                return
            self.cache.mkdir(parents=True,exist_ok=True)
            with (self.cache/'import.lock').open('a+b') as lock:
                lock.seek(0)
                try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
                except OSError:raise ValueError('另一个播放器正在提取音频，请稍后重试。')
                try:
                    self.populate(layout,config['native'])
                    self.commit(config,layout)
                finally:
                    lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
        except Exception as exc:self.update(phase='error',message=str(exc))

    def populate(self,layout,include_native):
        source=layout.source
        groups=[('wem','BGM',layout.spec['music'])]
        if include_native:groups.append(('native','原生 7.1.4',layout.native))
        tasks=[]
        for folder,label,entries in groups:
            for name,entry in entries.items():
                tasks.append((Path(folder)/(name+'.wem'),label,entry['size'],entry))
        for name,size in layout.spec['cues'].items():
            keys=[ENGINES[name]] if name in ENGINES else [layer[0] for layer in MIXES[name]]
            if any(layout.spec['effects'][str(key)].get('unavailable') for key in keys):continue
            tasks.append((Path('cockpit')/(name+'.wav'),'座舱音效',size,None))
        tasks=[task for task in tasks if not (task[3] and task[3].get('unavailable'))]
        self.update(done=0,total=len(tasks),message='正在检查已提取的素材')
        missing=[];space=0
        for rel,label,size,entry in tasks:
            if self.cancel.is_set():raise InterruptedError('已中断提取')
            if not self.cached(rel,size,entry['sha256'] if entry else None):
                missing.append((rel,label,entry))
                space+=size
        if not missing:return
        if source is None:raise ValueError(f'还缺 {len(missing)} 个素材。请选择游戏目录后继续提取。')
        if shutil.disk_usage(self.cache).free<space+96*1024**2:
            raise ValueError(f'磁盘空间不足，还需约 {space/1024**3:.2f} GiB。')
        with tempfile.TemporaryDirectory(dir=self.cache,prefix='import-') as tmp,self.codec() as codec:
            scratch=Path(tmp)
            for i,(rel,label,entry) in enumerate(missing,len(tasks)-len(missing)):
                if self.cancel.is_set():raise InterruptedError('已中断提取')
                self.update(done=i,message=f'正在提取 {label}　{i+1} / {len(tasks)}')
                dest=self.cache/rel
                dest.parent.mkdir(exist_ok=True)
                if entry:
                    temp=scratch/'media.part'
                    self.unpack(source,entry,temp,codec,rel.stem)
                else:temp=self.cue(rel.stem,scratch,layout,codec)
                if temp.parent==scratch:temp.replace(dest)

    def close(self):
        self.cancel.set()
        if self.thread:self.thread.join()
