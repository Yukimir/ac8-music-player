"""Exercise relocation, repacking, partial extraction and portable index reuse."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
from unittest.mock import patch
import zlib

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from game_import import LibraryImport
from song_identity import song_fingerprints
import pak_probe


def sha(data):
    return hashlib.sha256(data).hexdigest()


def record(raw, block=0):
    blocks=[zlib.compress(raw[i:i+block]) for i in range(0,len(raw),block)] if block else []
    payload=b''.join(blocks) if block else raw
    header=struct.pack('<QQQI20s',0,len(payload),len(raw),int(bool(block)),hashlib.sha1(payload).digest())
    if block:
        at=57+len(blocks)*16
        header+=struct.pack('<I',len(blocks))
        for data in blocks:
            header+=struct.pack('<QQ',at,at+len(data));at+=len(data)
    return header+struct.pack('<BI',0,block)+payload


def write_pak(path,records):
    # Exercise both tightly packed entries and the zero-filled alignment gap.
    first,*rest=records
    payload=first+b'\0'*(-len(first)%2048)+b''.join(rest)
    footer=struct.pack('<16sBIIQQ20s',bytes(16),0,0x5a6f12e1,11,len(payload),0,hashlib.sha1(payload).digest())
    path.write_bytes(payload+footer+b'Oodle'.ljust(160,b'\0'))


def reference(data):
    return dict(pak='pakchunk0-Windows.pak',at=987654321,sha256=sha(data),packed='0'*64,
                size=len(data),trim=0,last=len(data),blocks=[len(data)])


def finish(lib,game,persist=False):
    status=lib.start(str(game),persist,True)
    if status['phase']=='running':
        lib.thread.join(20)
        assert not lib.thread.is_alive()
    assert lib.status()['phase']=='ready',lib.status()


with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
    root=Path(tmp);base=root/'player';steam=root/'steamapps'
    game=steam/'common/Test Game/Game/Content/Paks';game.mkdir(parents=True)
    def set_build(number):
        (steam/'appmanifest_2288340.acf').write_text(
            f'"AppState"\n{{\n"appid" "2288340"\n"installdir" "Test Game"\n"buildid" "{number}"\n}}')
    set_build(100)
    library=base/'library';library.mkdir(parents=True)
    decoder=base/'decoder';decoder.mkdir()
    # The synthetic fixtures use zlib in place of the block decompressor.
    (decoder/'unpack_blocks.py').write_text(
        "import struct,sys,zlib\nf=sys.stdin.buffer\nwhile h:=f.read(8):\n"
        " n,s=struct.unpack('<II',h);data=zlib.decompress(f.read(n));assert len(data)==s\n"
        " sys.stdout.buffer.write(data);sys.stdout.buffer.flush()\n")
    old=b'old recording'*121;new=b'new known recording'*123
    native=b'multichannel'*92;removed=b'removed clip'*13;effect=b'bank member'*57
    data_offset=11
    def chunk(tag,payload):return struct.pack('<4sI',tag,len(payload))+payload
    bank=(chunk(b'BKHD',bytes(40))+chunk(b'DIDX',struct.pack('<III',17,data_offset,len(effect)))+
          chunk(b'DATA',bytes(data_offset)+effect))
    source=game/'updated-music.pak'
    write_pak(source,[record(bank,64),record(new,32),record(native),record(b'x'*len(removed))])
    def save(name,data):(library/name).write_text(json.dumps(data))
    save('import.json',dict(build='old',music={'1':reference(old),'2':reference(removed)},
                            effects={'17':reference(effect)},cues={}))
    save('native.json',{'3':reference(native)})
    save('pak-layouts.json',{'known':{'pakchunk0-Windows.pak':dict(footerSha256='known',shifts=[],music={
        '1':dict(recipe=reference(new),segment='4',timing=dict(length=6789,entry=100,exit=6000))})}})
    score=dict(segments={'4':dict(anc=[4],length=1234,lanes=[dict(clips=[dict(src='1',end=1234)])])},
               songs=[dict(id=10,order=[4],loops={'4':1},next={'4':None})])
    save('score.json',score)
    original=song_fingerprints(score,{'1':reference(old)},{})
    save('legacy-song-ids.json',original)
    copied=json.loads(json.dumps(score));copied['songs'][0]['title']='different display name'
    assert song_fingerprints(copied,{'1':{**reference(old),'at':0,'pak':'renamed.pak'}},{})==original
    copied['segments']['4']['beat']=24000
    assert song_fingerprints(copied,{'1':reference(old)},{})!=original
    stack.enter_context(patch('game_import.find_game',return_value=''))
    lib=LibraryImport(base)
    finish(lib,game)
    assert lib.layout.missing==('music/2',) and lib.status()['warning']
    assert lib.score()['segments']['4']['exit']==6000
    with lib.music('1',root) as file:assert file.read_bytes()==new
    with lib.music('native-3',root) as file:assert file.read_bytes()==native
    with lib.codec() as codec:
        out=root/'effect';lib.unpack(lib.source,lib.spec['effects']['17'],out,codec,'17')
        assert out.read_bytes()==effect
    try:
        with lib.music('2',root):raise AssertionError('accepted a different recording with the same size')
    except ValueError as exc:assert '2' in str(exc)
    with patch.object(pak_probe,'probe',side_effect=AssertionError('unexpected rescan')):
        warm=LibraryImport(base);finish(warm,game,True)
    assert (lib.cache/'wem/1.wem').read_bytes()==new and not (lib.cache/'wem/2.wem').exists()
    assert (lib.cache/'native/3.wem').read_bytes()==native
    cached,=(base/'indexes').glob('steam-100-*.json')
    first=json.loads(cached.read_bytes());assert first['gameVersion']=='steam-100'
    assert first['songs']['10']==lib.layout.songs['10']!=lib.legacy_songs['10']
    cached.write_bytes(b'incomplete')
    finish(lib,game)
    assert cached.read_bytes()!=b'incomplete'
    # Even identical Paks must be probed when Steam installs a new build.
    set_build(101)
    with patch.object(pak_probe,'probe',wraps=pak_probe.probe) as spy:
        updated=LibraryImport(base);updated.thread.join(20);spy.assert_called_once()
    other,=(base/'indexes').glob('steam-101-*.json')
    assert updated.layout.songs==lib.layout.songs and json.loads(other.read_bytes())['gameVersion']=='steam-101'
    assert json.loads(cached.read_bytes())==first
    set_build(100)
    with patch.object(pak_probe,'probe',side_effect=AssertionError('discarded old index')):
        assert LibraryImport(base).layout.game_version=='steam-100'
    # A new archive identity must invalidate the previous layout and missing list.
    write_pak(source,[record(removed),record(old,64),record(bank,32),record(native,64)])
    restarted=LibraryImport(base);restarted.thread.join(20)
    assert restarted.status()['phase']=='ready' and not restarted.layout.missing
    assert not restarted.layout.timings
    assert restarted.layout.songs['10']==restarted.legacy_songs['10']
    assert pak_probe.game_version(root,{}).startswith('pak-')
    with restarted.music('1',root) as file:assert file.read_bytes()==old
    with restarted.music('2',root) as file:assert file.read_bytes()==removed
print('Passed unknown archive, moved bank media, recompression, edition timing, partial import, cache repair and update.')
