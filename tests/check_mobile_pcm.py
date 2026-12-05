"""Channel identity, native ambience looping and PCM switching with an existing library."""
import json
import struct
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

repo=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(repo/'android/app/src/main/python'),str(repo/'app')]
from mobile_player import Player
from surround import FULL,native_matrix

with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    with wave.open(str(root/'music.wav'),'wb') as out:
        out.setparams((2,2,48000,0,'NONE',''))
        out.writeframes(bytes(4*8192))
    seg=dict(id=1,entry=0,exit=8192,length=8192,anc=[1],bar=0,beat=0,grid=0,gridOffset=0,marks=[],
             lanes=[dict(key='a',on=True,db=0,clips=[dict(src='a',at=0,end=8192,offset=0,env=[])])])
    song=dict(id=1,title='test',order=[1],next={},loops={},labels={})
    data=dict(songs={'1':song},segments={'1':seg},rules={},plans={},media={'a':'music'},cues={})
    catalog=root/'catalog.json'
    catalog.write_text(json.dumps(data))
    player=Player(root)
    player.select(1,'default')
    assert not any(player.render_pcm(32,'PCM16'))
    player.t.master=player.t.se_volume=1.
    for channels,mask in ((8,0x63f),(12,FULL)):
        samples=np.eye(channels,dtype='<f4')*.25
        file=str(channels)
        fmt=struct.pack('<HHIIHHHHI',0xfffe,channels,48000,48000*4*channels,4*channels,32,22,32,mask)
        fmt+=bytes.fromhex('0300000000001000800000aa00389b71')
        payload=samples.tobytes()
        (root/(file+'.wav')).write_bytes(struct.pack('<4sI4s4sI',b'RIFF',60+len(payload),b'WAVE',b'fmt ',40)
                                         +fmt+struct.pack('<4sI',b'data',len(payload))+payload)
        data['nativeCues']={'ambient':file}
        catalog.write_text(json.dumps(data))
        player.set_ambient('ambient')
        for dest in (0x63f,0x3f,0x60f,3):
            player.set_output(dest)
            for encoding in ('Float32','PCM24','PCM32','PCM16'):
                raw=player.render_pcm(channels,encoding)
                if encoding=='PCM24':
                    unpacked=np.frombuffer(raw,'u1').reshape(-1,3)
                    v=np.zeros((len(unpacked),4),'u1');v[:,1:]=unpacked
                    values=v.view('<i4').reshape(-1)/2**31
                elif encoding=='Float32':values=np.frombuffer(raw,'<f4')
                else:
                    size=2 if encoding=='PCM16' else 4
                    values=np.frombuffer(raw,'<i'+str(size))/2**(8*size-1)
                np.testing.assert_allclose(values.reshape(channels,-1),samples@native_matrix(dest)[:channels],atol=1/32768)
                if dest!=3 or encoding in ('PCM24','PCM32'):assert len(player.monitor())==channels*4
        assert player.t.playing
        # The same asset may also be selected as a standalone native clip.
        player.set_ambient('')
        data['media']['native-test']=file
        seg['lanes'][0]['clips'][0]['src']='native-test'
        catalog.write_text(json.dumps(data))
        player.select(1,'default')
        player.set_output(0x63f)
        samples_out=np.frombuffer(player.render_pcm(channels,'Float32'),'<f4').reshape(-1,8)
        np.testing.assert_allclose(samples_out,samples@native_matrix(0x63f)[:channels],atol=1e-6)
        seg['lanes'][0]['clips'][0]['src']='a'
        catalog.write_text(json.dumps(data))
        player.select(1,'default')
    player.set_ambient('')
    assert not any(player.render_pcm(20,'Float32'))
    player.close()
print('Passed 8/12-channel native impulses, rear/side/LFE routing, native loop and four PCM encodings.')
