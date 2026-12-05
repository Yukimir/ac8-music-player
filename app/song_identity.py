"""Stable identities for the audio and arrangement controls of each catalog song."""
from pak_probe import fingerprint


def song_fingerprints(score, music, native):
    segments=score['segments']
    rules=score.get('rules',{})
    segment_hashes={}
    for key,segment in segments.items():
        lanes=[]
        available=True
        for lane in segment.get('lanes',[]):
            clips=[]
            for clip in lane['clips']:
                source=music[clip['src']]
                available &= not source.get('unavailable') or source.get('cachedAudio',False)
                clips.append({**clip,'src':source['sha256']})
            lanes.append({**lane,'clips':clips})
        segment_hashes[key]=fingerprint({**segment,'lanes':lanes}) if available else None
    songs={}
    for song in score.get('songs',[]):
        parts={str(sid) for sid in song['order']}
        ancestors={str(a) for sid in parts for a in segments[sid]['anc']}
        transitions={a:rules[a] for a in ancestors if rules.get(a)}
        parts.update(str(rule['bridge']['id']) for rr in transitions.values() for rule in rr
                     if 'bridge' in rule and str(rule['bridge']['id']) in segments)
        hashes={key:segment_hashes[key] for key in parts}
        songs[str(song['id'])]=fingerprint([song['order'],song['loops'],song['next'],hashes,transitions]) if all(hashes.values()) else None
    for key,entry in native.items():
        if 'samples' not in entry:continue
        song_id=(2 if key.startswith('pak-') else 1)*2**32+int(key.removeprefix('pak-'))
        available=not entry.get('unavailable') or entry.get('cachedAudio')
        songs[str(song_id)]=fingerprint([entry['sha256'],entry['samples']]) if available else None
    return songs
