'use client';

import {useRef, useState} from 'react';

// MediaRecorder's streaming WebM may have no duration in its header. Chromium
// then scales its controls to the buffered fragment. Seek past the end once
// after the user opens a recording, then restore the starting position.
export function RecordingPlayer({src}:{src:string}){
  const player=useRef<HTMLVideoElement>(null);
  const probing=useRef(false);
  const playRequested=useRef(false);
  const [preparing,setPreparing]=useState(false);
  const [failed,setFailed]=useState(false);

  function restore(video:HTMLVideoElement,play:boolean){
    if(!probing.current)return;
    probing.current=false;
    setPreparing(false);
    video.currentTime=0;
    if(play&&video.paused)void video.play().catch(()=>{/* Native play control remains available. */});
  }

  return <>
    <video ref={player} src={src} controls playsInline preload="metadata"
      onLoadStart={()=>{probing.current=false;setPreparing(false);setFailed(false);}}
      onLoadedMetadata={({currentTarget:video})=>{
        if(video.duration!==Infinity)return;
        probing.current=true;
        playRequested.current=!video.paused;
        setPreparing(true);
        video.currentTime=86400;
      }}
      onPlay={()=>{if(probing.current)playRequested.current=true;}}
      onSeeked={({currentTarget:video})=>restore(video,playRequested.current)}
      onError={()=>{probing.current=false;setPreparing(false);setFailed(true);}}>
      Браузер не поддерживает воспроизведение видео.
    </video>
    {preparing&&<p role="status">Определяем длительность для перемотки…{' '}
      <button type="button" className="secondary" onClick={()=>{if(player.current)restore(player.current,true);}}>Смотреть сразу</button>
    </p>}
    {failed&&<p role="alert">Не удалось открыть видео. Обновите ссылку на запись и попробуйте снова.</p>}
  </>;
}
