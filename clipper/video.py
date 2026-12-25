"""Finite YouTube video ingestion and local audio/keyframe highlight scanning."""
from __future__ import annotations

import math
import shutil
import statistics
import threading
import time
from pathlib import Path

import numpy as np

from .core import DATA,Config,atomic_json,binary,probe,run
from .links import parse_video_link


class VideoCancelled(Exception): pass


def validate_video_info(info):
    if not info or info.get('_type') in ('playlist','multi_video'):
        raise ValueError('Use a single YouTube video link')
    if info.get('is_live') or info.get('live_status') in ('is_live','is_upcoming'):
        raise ValueError('This is a live or upcoming broadcast. Use a video or a completed broadcast.')
    if not info.get('duration') or info['duration']<=0:
        raise ValueError('This video is not yet available as a finite recording')


def download_video(url,cfg,stop,progress):
    from yt_dlp import YoutubeDL
    from .discovery import QuietLogger
    url=parse_video_link(url)
    video_id=url.rsplit('=',1)[-1]
    folder=DATA/'videos'/video_id
    folder.mkdir(parents=True,exist_ok=True)
    last_update=[0]
    def guard():
        if stop.is_set(): raise VideoCancelled('Video processing stopped')
        if shutil.disk_usage(DATA).free<cfg.minimum_free_gb*1024**3:
            raise RuntimeError('Video download stopped because the disk reserve was reached')
    def hook(data):
        guard()
        if time.monotonic()-last_update[0]<.4: return
        last_update[0]=time.monotonic()
        total=data.get('total_bytes') or data.get('total_bytes_estimate') or 0
        percent=min(99,100*data.get('downloaded_bytes',0)/total) if total else 0
        progress('downloading',percent,{'downloaded_bytes':data.get('downloaded_bytes',0)})
    options={'quiet':True,'logger':QuietLogger(),'noplaylist':True,'socket_timeout':15,'retries':1,'extractor_retries':1,
        'format':'bv+ba/b','format_sort':['res:1080','vcodec:h264'],'merge_output_format':'mkv',
        'outtmpl':str(folder/'source.%(ext)s'),'ffmpeg_location':str(Path(binary('ffmpeg')).parent),
        'progress_hooks':[hook],'concurrent_fragment_downloads':2,'continuedl':True,'overwrites':False}
    progress('reading video',0,{})
    guard()
    with YoutubeDL(options) as ydl:
        info=ydl.extract_info(url,download=False)
        validate_video_info(info)
        guard()
        # Metadata is checked before download, so a live URL never becomes an endless recording.
        progress('downloading',0,{'title':info.get('title',''),'channel':info.get('channel') or info.get('uploader') or 'YouTube',
                                  'duration':info['duration']})
        info=ydl.extract_info(url,download=True)
    guard()
    paths=[folder/'source.mkv',folder/'source.mp4',folder/'source.webm']
    paths.extend(folder.glob('source.*'))
    source=next((p for p in paths if p.is_file() and p.suffix.lower() in ('.mkv','.mp4','.webm','.mov')),None)
    if not source: raise RuntimeError('YouTube download finished without a usable video file')
    media=probe(source)
    v=next(x for x in media['streams'] if x['codec_type']=='video')
    metadata={'id':video_id,'url':url,'title':info.get('title') or 'YouTube video',
              'channel':info.get('channel') or info.get('uploader') or 'YouTube','game':info.get('game') or 'YouTube video',
              'duration':float(media['format']['duration']),'width':v['width'],'height':v['height'],
              'path':str(source),'created':time.time()}
    atomic_json(folder/'video.json',metadata)
    return metadata


def scan_video(source,cfg,stop,progress):
    import av
    duration=source['duration'];step=cfg.segment_seconds
    bins={};previous=None;last_update=0
    def bucket(t):
        index=max(0,int(t//step))
        return bins.setdefault(index,{'energy':0.,'samples':0,'peak':0.,'motion':[]})
    with av.open(source['path']) as container:
        video=container.streams.video[0]
        video.codec_context.skip_frame='NONKEY'
        video.codec_context.thread_count=2
        for packet in container.demux():
            if stop.is_set(): raise VideoCancelled('Video scan stopped')
            if packet.stream.type not in ('audio','video'): continue
            for frame in packet.decode():
                t=max(0,float(frame.time or 0))
                row=bucket(t)
                if isinstance(frame,av.AudioFrame):
                    arr=frame.to_ndarray()
                    scale=np.iinfo(arr.dtype).max if np.issubdtype(arr.dtype,np.integer) else 1
                    samples=arr.astype(np.float32)/scale
                    if not samples.size: continue
                    row['energy']+=float(np.sum(samples*samples));row['samples']+=samples.size
                    row['peak']=max(row['peak'],float(np.max(np.abs(samples))))
                elif isinstance(frame,av.VideoFrame):
                    image=frame.reformat(width=80,height=45,format='gray').to_ndarray().astype(np.float32)
                    if previous is not None: row['motion'].append(float(np.mean(np.abs(image-previous)))/255)
                    previous=image
                if time.monotonic()-last_update>.5:
                    last_update=time.monotonic()
                    progress('scanning',min(99,t/max(1,duration)*100),{'scanned_seconds':round(t),'duration':duration})
    result=[]
    for index,row in sorted(bins.items()):
        rms=math.sqrt(row['energy']/max(1,row['samples']))
        result.append({'moment':min(duration,(index+.5)*step),'rms_db':round(20*math.log10(max(1e-7,rms)),2),
                       'motion':float(np.mean(row['motion'])) if row['motion'] else 0,'peak':row['peak'],
                       'width':source['width'],'height':source['height']})
    progress('scanning',100,{'scanned_seconds':duration,'duration':duration})
    return result


def choose_video_highlights(rows,duration,cfg):
    active=[r for r in rows if r['rms_db']>-48 or r['motion']>.012]
    if not active: return []
    db=statistics.median(r['rms_db'] for r in active)
    motion=statistics.median(r['motion'] for r in active)
    db_mad=max(3,statistics.median(abs(r['rms_db']-db) for r in active)*1.4826)
    motion_mad=max(.015,statistics.median(abs(r['motion']-motion) for r in active)*1.4826)
    scored=[]
    for r in active:
        score=max(0,(r['rms_db']-db)/db_mad)*1.5+max(0,(r['motion']-motion)/motion_mad)*1.7+min(3,r['motion']*10)
        if r['rms_db']>-38: score+=.8
        scored.append({**r,'score':round(score,3),'reason':'video highlight','features':{k:r[k] for k in ('rms_db','motion','peak','width','height')}})
    limit=min(12,max(1,math.ceil(duration/180)))
    chosen=[]
    for row in sorted(scored,key=lambda r:r['score'],reverse=True):
        window=video_window(row['moment'],duration,cfg)
        if any(max(window[0],p['window'][0])<min(window[1],p['window'][1]) for p in chosen): continue
        chosen.append({**row,'window':window})
        if len(chosen)>=limit: break
    return sorted(chosen,key=lambda r:r['moment'])


def video_window(moment,duration,cfg):
    length=min(duration,cfg.clip_seconds)
    start=min(max(0,moment-cfg.pre_roll_seconds),max(0,duration-length))
    return round(start,3),round(min(duration,start+length),3)


def extract_video_window(source,start,end,destination,cfg):
    media=probe(source)
    audio=any(x['codec_type']=='audio' for x in media['streams'])
    args=[binary('ffmpeg'),'-v','error','-y','-ss',f'{start:.3f}','-i',source]
    if not audio: args+=['-f','lavfi','-i','anullsrc=r=48000:cl=stereo']
    args+=['-t',f'{end-start:.3f}','-map','0:v:0','-map','0:a:0' if audio else '1:a:0',
           '-c:v','libx264','-preset','veryfast','-crf','18','-threads',str(cfg.render_threads),
           '-c:a','aac','-b:a','160k','-movflags','+faststart',str(destination)]
    run(args,timeout=max(120,int((end-start)*10)))
