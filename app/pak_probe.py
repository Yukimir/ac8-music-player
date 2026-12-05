"""Locate catalogued Wwise media in the readable entries of an AC8 Unreal Pak."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import struct
import tempfile
import time


FOOTER_SIZE = 221
BLOCK = 65536
EMPTY_HASH = hashlib.sha1(b'').digest()


class UnsupportedPak(ValueError):
    pass


def archive_ids(source):
    ids = {}
    if source:
        for path in sorted(source.glob('*.pak')):
            with path.open('rb') as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - FOOTER_SIZE))
                ids[path.name] = (size, hashlib.sha256(stream.read()).hexdigest())
    return ids


def fingerprint(value):
    data=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
    return hashlib.sha256(data).hexdigest()


def game_version(source, identities):
    for game in (source, *source.parents):
        common=game.parent
        if common.name.casefold()!='common' or common.parent.name.casefold()!='steamapps':continue
        try:text=(common.parent/'appmanifest_2288340.acf').read_text(encoding='utf-8-sig')
        except (FileNotFoundError,UnicodeError):break
        fields=dict(re.findall(r'^\s*"(appid|installdir|buildid)"\s+"([^"]+)"',text,re.M))
        if (fields.get('appid')=='2288340' and fields.get('installdir','').casefold()==game.name.casefold()
                and re.fullmatch('[0-9]{1,20}',fields.get('buildid',''))):
            return 'steam-'+fields['buildid']
        break
    return 'pak-'+fingerprint(identities)[:20]


def index_header(source, catalog_id, identities):
    return dict(format=3, gameVersion=game_version(source,identities), catalog=catalog_id,
                archives={k:list(v) for k,v in identities.items()})


def cache_path(directory, header):
    return directory/(header['gameVersion']+'-'+fingerprint(header)[:20]+'.json')


def valid_recipe(recipe, versions, identities):
    if not isinstance(recipe, dict) or recipe.get('pak') not in identities:return False
    size = recipe.get('size')
    if not any(size == v['size'] and recipe.get('sha256') == v['sha256'] for v in versions):return False
    at = recipe.get('at')
    if type(at) is not int or at < 0:return False
    if recipe.keys() - {'pak','at','size','stored','sha256','packed','blocks','blockSize','last','trim'}:return False
    if recipe.get('stored'):
        return recipe.get('packed') == recipe['sha256'] and at+size <= identities[recipe['pak']][0]
    blocks = recipe.get('blocks')
    block = recipe.get('blockSize', BLOCK)
    trim, last = recipe.get('trim'), recipe.get('last')
    return (isinstance(blocks,list) and bool(blocks) and type(block) is int and 0 < block <= BLOCK
            and all(type(n) is int and 0 < n <= 131072 for n in blocks)
            and type(last) is int and 0 < last <= block and type(trim) is int and 0 <= trim < block
            and (len(blocks)-1)*block < trim+size <= (len(blocks)-1)*block+last
            and at+sum(blocks) <= identities[recipe['pak']][0] and isinstance(recipe.get('packed'),str)
            and len(recipe['packed']) == 64)


def read_index(path, header, variants):
    try:
        doc=json.loads(path.read_bytes())
        checksum=doc.pop('checksum')
        if all(doc[k]==v for k,v in header.items()) and fingerprint(doc)==checksum:
            result=doc['entries']
            identities=header['archives']
            if isinstance(result, dict) and all(k in variants and valid_recipe(v, variants[k], identities)
                                                for k,v in result.items()):
                return result
    except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def write_index(path, header, entries, songs):
    doc={**header,'entries':entries,'songs':songs}
    doc['checksum']=fingerprint(doc)
    data=json.dumps(doc,ensure_ascii=False,separators=(',',':')).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def decode_block(codec, packed, size):
    if not 0 < len(packed) <= 131072 or not 0 < size <= BLOCK:
        raise ValueError('音频压缩块大小无效')
    codec.stdin.write(struct.pack('<II', len(packed), size))
    codec.stdin.write(packed)
    codec.stdin.flush()
    block = codec.stdout.read(size)
    if len(block) != size:raise ValueError('资源块解压失败，请检查游戏文件和播放器解码器。')
    return block


@dataclass(slots=True)
class Entry:
    pos: int
    data: int
    packed: int
    size: int
    block: int   # 0 for stored bytes

    def recipe(self, buf, pak, offset, size):
        if offset < 0 or size <= 0 or offset + size > self.size:
            raise ValueError('音库条目越界')
        if not self.block:
            return dict(pak=pak, at=self.data + offset, size=size, stored=True)
        first, last = offset // self.block, (offset + size - 1) // self.block
        table = self.pos + 52 + 16 * first
        at, end = struct.unpack_from('<QQ', buf, table)
        cursor = at
        lengths = []
        for i in range(last - first + 1):
            start, end = struct.unpack_from('<QQ', buf, table + i * 16)
            if (start != cursor or not 0 < end-start <= 131072 or
                    start+self.pos < self.data or end+self.pos > self.data+self.packed):
                raise ValueError('资源包中的音频块位置无效')
            lengths.append(end-start)
            cursor = end
        recipe = dict(pak=pak, at=self.pos+at, size=size, trim=offset % self.block,
                      last=min(self.block, self.size-last*self.block), blocks=lengths)
        if self.block != BLOCK:recipe['blockSize'] = self.block
        return recipe


def entries(buf, check):
    footer = len(buf)-FOOTER_SIZE
    if footer < 0:raise UnsupportedPak('资源包尾部不完整')
    magic, version, limit, index_size = struct.unpack_from('<IIQQ', buf, footer+17)
    if magic != 0x5A6F12E1 or version != 11:
        raise UnsupportedPak('尚不支持此资源包格式')
    if limit+index_size > footer:raise ValueError('资源包索引越界')
    methods = [buf[footer+61+i*32:footer+93+i*32].rstrip(b'\0').lower() for i in range(5)]
    pos = 0
    while pos < limit:
        check()
        # Small entries may share an alignment page. Read a header at the exact
        # end first; a zero-filled gap advances to the next 2 KiB boundary.
        origin, packed, size, method = struct.unpack_from('<QQQI', buf, pos)
        count = struct.unpack_from('<I', buf, pos+48)[0] if method else 0
        data = pos + (57 + 16*count if method else 53)
        valid = (origin == 0 and method <= len(methods) and data+packed <= limit and
                 (size > 0 and packed > 0 or not method and not size and not packed
                  and buf[pos+28:pos+48] == EMPTY_HASH) and (method or size == packed))
        if valid:
            flag, block = struct.unpack_from('<BI', buf, data-5)
            valid = flag in (0, 1) and (not method or block and count == (size+block-1)//block)
        if not valid:
            aligned = min((pos+2047)//2048*2048, limit)
            if aligned <= pos or any(buf[pos:aligned]):raise ValueError(f'资源包条目格式异常，位置 {pos}')
            pos = aligned
            continue
        extent = (packed+15)//16*16 if flag else packed
        if data+extent > limit:raise ValueError('资源包条目不完整')
        if not flag and size and (not method or methods[method-1] == b'oodle' and block <= BLOCK):
            yield Entry(pos, data, packed, size, block if method else 0)
        pos = data+extent


def raw_blocks(buf, recipe, codec):
    start = recipe['at']
    remaining = recipe['size']
    if recipe.get('stored'):
        for offset in range(0, remaining, BLOCK):
            yield buf[start+offset:start+min(remaining, offset+BLOCK)]
        return
    for index, length in enumerate(recipe['blocks']):
        size = recipe['last'] if index == len(recipe['blocks'])-1 else recipe.get('blockSize', BLOCK)
        block = decode_block(codec, buf[start:start+length], size)
        start += length
        if index == 0:block = block[recipe['trim']:]
        yield block[:remaining]
        remaining -= min(len(block), remaining)


def match(buf, recipe, candidates, codec):
    size = recipe['size'] if recipe.get('stored') else sum(recipe['blocks'])
    start = recipe['at']
    with memoryview(buf)[start:start+size] as data:
        packed = hashlib.sha256(data).hexdigest()
    raw = packed if recipe.get('stored') else None
    for entry in candidates:
        if (packed == entry['packed'] and recipe.get('blocks') == entry.get('blocks') and
                recipe.get('trim') == entry.get('trim') and recipe.get('last') == entry.get('last') and
                recipe.get('blockSize', BLOCK) == entry.get('blockSize', BLOCK)):
            return {**recipe, 'packed':packed, 'sha256':entry['sha256']}
    if raw is None:
        sha = hashlib.sha256()
        for block in raw_blocks(buf, recipe, codec):sha.update(block)
        raw = sha.hexdigest()
    if any(entry['sha256'] == raw for entry in candidates):
        return {**recipe, 'packed':packed, 'sha256':raw}
    return None


def read_range(buf, row, offset, size, codec):
    return b''.join(raw_blocks(buf, row.recipe(buf, '', offset, size), codec))


def bank_media(buf, row, wanted, codec):
    # DIDX identifies a WEM by its Wwise ID, even when other bank members move.
    prefix = read_range(buf, row, 0, min(row.size, 64), codec)
    if len(prefix) < 8 or not prefix.startswith(b'BKHD'):return
    pos = 8 + struct.unpack_from('<I', prefix, 4)[0]
    locations = {}
    while pos+8 <= row.size:
        header = prefix[pos:pos+8] if pos+8 <= len(prefix) else read_range(buf, row, pos, 8, codec)
        tag, size = struct.unpack('<4sI', header)
        pos += 8
        if size > row.size-pos:return
        if tag == b'DIDX':
            if size % 12 or size > 16*1024**2:return
            table = read_range(buf, row, pos, size, codec) if size else b''
            locations = {key:(off,n) for key,off,n in struct.iter_unpack('<III', table) if key in wanted}
            if not locations:return
        if tag == b'DATA':
            for key,(offset,n) in locations.items():
                if n and offset+n <= size:yield key,pos+offset,n
            return
        pos += size


def probe(source, names, variants, codec, report, cancel):
    found = {}
    by_size = defaultdict(list)
    bank_ids = {}
    for key, versions in variants.items():
        if key.startswith('effects/'):
            bank_ids[int(key.split('/')[1])] = key
        else:
            for size in {v['size'] for v in versions}:by_size[size].append(key)

    last_report = time.monotonic()
    def check():
        nonlocal last_report
        if cancel.is_set():raise InterruptedError('已中断音频索引探查')
        now = time.monotonic()
        if now-last_report >= 0.5:
            report(name, len(found), len(variants))
            last_report = now

    for name in names:
        if len(found) == len(variants):break
        check()
        report(name, len(found), len(variants))
        with (source/name).open('rb') as stream:
            if stream.seek(0, os.SEEK_END) < FOOTER_SIZE:continue
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as buf:
                try:rows = list(entries(buf, check))
                except UnsupportedPak:continue
                for row in rows:
                    check()
                    for key in by_size.get(row.size, ()):
                        if key in found:continue
                        candidates = [v for v in variants[key] if v['size'] == row.size]
                        recipe = match(buf, row.recipe(buf, name, 0, row.size), candidates, codec)
                        if recipe:found[key] = recipe
                # Search larger banks first; only read a prefix of unrelated files.
                wanted = {i for i,k in bank_ids.items() if k not in found}
                for row in sorted(rows, key=lambda r:r.size, reverse=True) if wanted else ():
                    check()
                    if row.size < min(variants[bank_ids[i]][0]['size'] for i in wanted):break
                    for ident,offset,size in bank_media(buf, row, wanted, codec):
                        key = bank_ids[ident]
                        candidates = [v for v in variants[key] if v['size'] == size]
                        if candidates:
                            recipe = match(buf, row.recipe(buf, name, offset, size), candidates, codec)
                            if recipe:
                                found[key] = recipe
                                wanted.discard(ident)
                    if not wanted:break
        report(name, len(found), len(variants))
    return found
