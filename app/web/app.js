'use strict'
const $=id=>document.getElementById(id)
const safe=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
let state,selected,committed,folder=0,folderNames=[],catalog=[],tag='',urls=[],generation=0
let training=location.hash==='#training'
const remote=window.AgentHub
const permitted=capability=>!remote||state?.permissions?.includes(capability)
let key=remote?'':sessionStorage.getItem('owner')||''
if(!remote&&/^#login=[A-Za-z0-9_-]{32,120}$/.test(location.hash)){
 key=location.hash.slice(7);history.replaceState(null,'',location.pathname)
}
function notice(s){$('alert').hidden=!s;$('alert').textContent=s}
async function request(path,data,signal){
 if(data&&path!=='review'&&path!=='refresh'&&(lastReview()||saving))throw Error('Дождитесь сохранения оценки и повторите.')
 if(path==='review'&&!signal&&AbortSignal.timeout)signal=AbortSignal.timeout(15000)
 const r=remote?await remote.request(path,data,signal,state?.settings_version):
  await fetch('/api/'+path,{method:data?'POST':'GET',headers:{Authorization:'Bearer '+key,'Content-Type':'application/json'},body:data?JSON.stringify(data):undefined,signal})
 if(!r.ok){
  const error=Error(r.status===401?'Проверьте ключ доступа':r.status===409?(await r.text()||'Данные изменились. Обновите состояние.'):'Запрос не выполнен. Повторите попытку.')
  error.status=r.status
  throw error
 }
 return r.json()
}
function action(id,fn){$(id).onclick=async()=>{let b=$(id);if(b.disabled)return;b.disabled=true;notice('');try{await fn()}catch(e){notice(e.message)}finally{b.disabled=false;if(lastFlow&&["scan","runFlow","pauseFlow","trainNow"].includes(id))renderFlow(lastFlow);if(id==='apply')showSources();if(id==='release')b.disabled=!tag}}}
const inFolder=(n,i)=>n===folderNames.length-2?catalog[i][4]:n===0|| (n===folderNames.length?selected.has(i):n===folderNames.length-1?!catalog[i][2].length:catalog[i][2].includes(n))
const members=n=>catalog.map((r,i)=>i).filter(i=>inFolder(n,i))
function buildFolders(){ $("folders").innerHTML=folderNames.map((name,n)=>`<div class="folder">${n?'<label><input type="checkbox" aria-label="Все каналы папки «'+safe(name)+'»" data-check="'+n+'"></label>':''}<button data-folder="${n}">${safe(name)}<span></span></button></div>`).join('') }
const days=new Map()
const savedDay=i=>state.training_dates?.[catalog[i][3]]||state.default_day||state.today
const dayFor=i=>days.get(i)??(committed.has(i)?savedDay(i):$('since').value)
const sourceLabels={unread:'С непрочитанных',date:'С даты',connected:'С момента подключения'}
function sourceHint(){
 const mode=$('sourceStart').value
 $('startDay').hidden=mode!=='date'
 $('pickInfo').textContent={
  unread:'При добавлении канала начнём с непрочитанных постов.',
  date:'Начнём с 00:00 по Москве выбранного дня. Уже подключённые каналы продолжат с прежней позиции.',
  connected:'Возьмём только посты, опубликованные после сохранения выбора.'
 }[mode]+' При сборе Telegram отметит прочитанными все сообщения до последнего полностью скачанного поста включительно.'
}
function sourceBadge(i){
 if(training||!selected.has(i))return ''
 const saved=committed.has(i)
 const start=state.source_starts?.[catalog[i][3]]
 const mode=saved?(start?.mode||'connected'):$('sourceStart').value
 const day=saved?start?.day:$('sourceDay').value
 let label=mode==='date'&&day?'С '+day.split('-').reverse().join('.'):sourceLabels[mode]
 if(saved&&start?.after_history){
  label='После обучения · с '+new Date(start.since*1000).toLocaleString('ru-RU',{timeZone:'Europe/Moscow'})+' МСК'
 }
 return '<small class="sourceBadge">'+(saved?'Сохранено · ':'Новый · ')+safe(label)+'</small>'
}
$('sourceStart').onchange=()=>{sourceHint();showSources()}
$('sourceDay').oninput=()=>showSources()
function resetLiveUnread(){
 const available=typeof state.live_unread==='boolean'
 $('liveUnreadSettings').hidden=training||!available
 $('liveUnread').disabled=!available||!permitted('collection')
 $('liveUnread').checked=state.live_unread===true
 $('liveUnreadStatus').textContent=available?'Сохранено · '+(state.live_unread?'включено':'выключено')+
  (permitted('collection')?'':' · Изменение доступно с правом на сбор'):''
}
function liveUnreadChanged(){
 return !training&&permitted('collection')&&typeof state.live_unread==='boolean'&&$('liveUnread').checked!==state.live_unread
}
$('liveUnread').onchange=()=>{$('note').textContent='';updateCommit()}
function updateCommit(){
 const dirty=liveUnreadChanged()||selected.size!==committed.size||[...selected].some(i=>!committed.has(i)||training&&dayFor(i)!==savedDay(i))
 const added=[...selected].filter(i=>!committed.has(i)).length
 const invalid=training?[...selected].some(i=>!dayFor(i)||dayFor(i)<"2013-01-01"||dayFor(i)>state.today)
  :added>0&&$('sourceStart').value==='date'&&!$('sourceDay').validity.valid
 $('selectedCount').textContent='Выбрано каналов · '+selected.size
 $('msg').textContent=invalid?'Проверьте даты выбранных каналов':dirty?(selected.size||!committed.size?'Есть несохранённые изменения':(training?'Сохранение очистит выбор для обучения':'Сохранение остановит сбор со всех внешних каналов')):'Изменений нет'
 $('undo').disabled=!dirty
 const addOnly=!training&&permitted('basic')&&state.collection_paused&&
  $('sourceStart').value!=='unread'&&[...committed].every(i=>selected.has(i))
 $('apply').disabled=!(permitted('collection')||addOnly)||!dirty||invalid
 $('applyDay').disabled=!selected.size||!$('since').validity.valid
}
$('since').oninput=updateCommit
$('applyDay').onclick=()=>{
 for(const i of selected)days.set(i,$('since').value)
 $('note').textContent=''
 showSources()
}
$('catalog').oninput=e=>{
 const input=e.target.closest('input[data-day]')
 if(!input)return
 days.set(+input.dataset.day,input.value)
 $('note').textContent=''
 updateCommit()
}
const portraits=new Map()
const inlineImages=new Map()
function thumbnail(data,type){
 if(!remote)return 'data:'+type+';base64,'+data
 if(!inlineImages.has(data)){
  const bytes=Uint8Array.from(atob(data),x=>x.charCodeAt(0))
  inlineImages.set(data,URL.createObjectURL(new Blob([bytes],{type})))
 }
 return inlineImages.get(data)
}
function discardOldIcons(){
 const valid=new Set(state.catalog.channels.filter(c=>c.photo).map(c=>c.id+'/'+c.photo))
 for(const [path,task] of portraits)if(!valid.has(path)){
  portraits.delete(path)
  task.then(url=>{if(url)URL.revokeObjectURL(url)})
 }
}
const visible=new Set()
let activeIcons=0
function paintIcon(el,url){
 const img=new Image()
 img.alt=''
 img.onload=()=>{if(el.isConnected)el.replaceChildren(img)}
 img.src=url
}
async function fetchIcon(el){
 const path=el.dataset.icon
 if(!portraits.has(path)){
  const task=(remote?remote.fetch('panel/avatar/'+path):fetch('/api/avatar/'+path,{headers:{Authorization:'Bearer '+key}}))
    .then(r=>r.ok?r.blob():null).then(blob=>blob?URL.createObjectURL(blob):null).catch(()=>null)
  portraits.set(path,task)
 }
 const image=await portraits.get(path)
 if(image)paintIcon(el,image)
 else portraits.delete(path)
}
function drainIcons(){
 while(activeIcons<3&&visible.size){
  const el=visible.values().next().value
  visible.delete(el)
  if(!el.isConnected)continue
  iconObserver.unobserve(el)
  activeIcons++
  fetchIcon(el).finally(()=>{activeIcons--;drainIcons()})
 }
}
const iconObserver=new IntersectionObserver(entries=>{
 for(const entry of entries){
  if(entry.isIntersecting)visible.add(entry.target)
  else visible.delete(entry.target)
 }
 drainIcons()
},{rootMargin:'100px'})
function icon(i){
 const [name,,,,,photo,thumb]=catalog[i]
 const initials=name.trim().split(/\s+/).slice(0,2).map(x=>Array.from(x)[0]).join('').toUpperCase()
 const src=thumb?'<img alt="" src="'+safe(thumbnail(thumb,'image/jpeg'))+'">':safe(initials)
 const path=photo?' data-icon="'+safe(catalog[i][3]+'/'+photo)+'"':''
 return '<span class="av" aria-hidden="true"'+path+'>'+src+'</span>'
}
function dayField(i){
 if(!training||!selected.has(i))return ''
 return '<label class="dayField">С<input type="date" required min="2013-01-01" max="'+state.today+'" data-day="'+i+'" aria-label="Начало обучения · '+safe(catalog[i][0])+'" value="'+safe(dayFor(i))+'"></label>'
}
function showSources(moveFocus){
if(training){
 for(const i of days.keys())if(!selected.has(i))days.delete(i)
 for(const i of selected)if(!days.has(i))days.set(i,dayFor(i))
}
const q=$('query').value.trim().toLowerCase().replace(/^@/,'')
$('folders').querySelectorAll('button').forEach((b,n)=>{
let a=members(n),count=a.filter(i=>selected.has(i)).length
b.setAttribute('aria-pressed',n===folder);b.parentNode.classList.toggle('active',n===folder)
b.querySelector('span').textContent=n?count+'/'+a.length:a.length
if(n){const c=b.parentNode.querySelector('input');c.checked=count===a.length&&a.length>0;c.indeterminate=count>0&&count<a.length;c.disabled=!a.length}
})
$('chosen').textContent='Выбранные · '+selected.size;$('chosen').setAttribute('aria-pressed',folder===folderNames.length)
let ids=members(folder).filter(i=>(catalog[i][0]+' '+catalog[i][1]).toLowerCase().includes(q))
$('found').textContent='Показано · '+ids.length
$('catalog').innerHTML=ids.map(i=>{
const [name,user]=catalog[i]
return `<div class="channel"><button data-peer="${i}" class="tile" aria-pressed="${selected.has(i)}">${icon(i)}<strong>${safe(name)}</strong><small>${user?'@'+safe(user):'Частный канал'}</small><span class="tick" aria-hidden="true">✓</span></button>${dayField(i)}${sourceBadge(i)}</div>`
}).join('')||'<div class="nofound"><p style="margin:auto">'+(q?'Совпадений нет':'Нет доступных каналов')+'</p><button class="plain" id="allSources">Показать все каналы</button></div>'
iconObserver.disconnect()
visible.clear()
$('catalog').querySelectorAll('[data-icon]').forEach(el=>iconObserver.observe(el))
updateCommit()
$('sourceState').textContent=state.sources.length?'Подключено · '+state.sources.length:'Каналы не выбраны'
 $('trainingState').textContent=state.training.length?state.training.map(id=>{
  const day=state.training_dates[id]||state.default_day
  return (state.catalog.channels.find(c=>c.id===id)?.name||id)+(day?' с '+day.split('-').reverse().join('.'):'')
 }).join(', '):'Каналы не выбраны'

if(moveFocus!==undefined){let next=$('catalog').querySelector('[data-peer="'+moveFocus+'"]')||$('catalog').querySelector('button');next?.focus({preventScroll:true})}
}
function pickFolder(n){folder=n;$('query').value='';showSources()}
$('query').oninput=()=>showSources()
$('chosen').onclick=()=>pickFolder(folder===folderNames.length?0:folderNames.length)
$('folders').onclick=e=>{let b=e.target.closest('button');if(b){pickFolder(+b.dataset.folder);b.parentNode.scrollIntoView({block:'nearest',inline:'nearest'})}}
$('folders').onchange=e=>{let t=e.target;members(+t.dataset.check).forEach(i=>t.checked?selected.add(i):selected.delete(i));$('note').textContent='';showSources()}
$('catalog').onclick=e=>{let b=e.target.closest('button');if(!b)return;if(b.id==='allSources'){pickFolder(0);$('query').focus();return}let i=+b.dataset.peer;selected.has(i)?selected.delete(i):selected.add(i);$('note').textContent='';showSources(i)}

$('undo').onclick=()=>{
 if(!training){
  $('sourceStart').value=permitted('collection')?'unread':'connected'
  $('sourceDay').value=state.today
  sourceHint()
  resetLiveUnread()
 }
 days.clear();$('since').value=state.default_day||state.today;selected=new Set(committed);pickFolder(0);$('query').focus()
}
action('apply',async()=>{
 let next=new Set(selected)
 if((training&&committed.size||[...committed].some(i=>!next.has(i)))&&!confirm('Сохранить изменения? Выдача остановится, прогнозы будут пересчитаны, ожидающие предложения будут отозваны.'))return
 const payload={ids:[...next].map(i=>catalog[i][3]),rev:training?state.training_rev:state.rev}
 if(training)payload.dates=Object.fromEntries([...next].map(i=>[catalog[i][3],dayFor(i)]))
 else{
  payload.start=$('sourceStart').value
  if(payload.start==='date'&&$('sourceDay').validity.valid)payload.day=$('sourceDay').value
  if(liveUnreadChanged())payload.live_unread=$('liveUnread').checked
 }
 $('sources').inert=true
 try{
  await request(training?'training':'sources',payload)
  const message='live_unread' in payload?'Настройки сбора сохранены':'Список сохранён'
  await load(message);$('note').textContent=message;showSources()
 }finally{$('sources').inert=false}
})
let inSources=false,catalogSync=null
$('refresh').onclick=()=>permitted('telegram')?reloadCatalog():load()
function initSources(){
 discardOldIcons()
 training=location.hash==='#training'
 $('note').textContent=''
 $('externalTab').setAttribute('aria-pressed',!training)
 $('trainingTab').setAttribute('aria-pressed',training)
 $('pickTitle').textContent=training?'Каналы для обучения':'Каналы Telegram'
 $('startTools').hidden=training
 resetLiveUnread()
 $('sourceStart').value=permitted('collection')?'unread':'connected'
 $('sourceDay').max=$('sourceDay').value=state.today
 if(training)$('pickInfo').textContent='История начинается в 00:00 по Москве, включая выбранный день. Дату можно изменить под карточкой канала. Если канал есть в «Новых постах», история заканчивается перед началом внешнего сбора.'
 else sourceHint()
 days.clear()
 $('dateTools').hidden=!training
 $('since').max=state.today
 $('since').value=state.default_day||state.today
 $('connect').hidden=state.account||!state.qr_enabled
 $('refresh').hidden=!state.account
 $('apply').textContent=training?'Сохранить для обучения':'Сохранить выбор'
 rebuildCatalog()
 selected=new Set(committed)
 pickFolder(0)
 readerStatus()
}
function rebuildCatalog(draft=[]){
 const chosen=training?state.training:state.sources
 folderNames=['Все',...state.catalog.folders.map(f=>f.title),'Архив','Без папки']
 const folders=state.catalog.folders.map(f=>f.id)
 catalog=state.catalog.channels.filter(c=>training||!state.excluded.includes(c.id)).map(c=>[c.name||'Без названия',c.user,c.folders.map(id=>folders.indexOf(id)+1).filter(Boolean),c.id,!!c.archived,c.photo,c.thumb])
 const index=new Map(catalog.map((row,i)=>[row[3],i]))
 for(const id of [...chosen,...draft])if(!index.has(id)){
  index.set(id,catalog.length);catalog.push(['Недоступен · '+id,'',[],id])
 }
 committed=new Set(chosen.map(id=>index.get(id)))
 buildFolders()
 return index
}
function readerStatus(){
 $('reader').textContent=!state.account?(state.qr_enabled?'Подключите Telegram, чтобы увидеть свои каналы.':'Вход в Telegram ещё не настроен.'):state.reader==='online'?'Список получен из Telegram':
 state.reader==='loading'?'Получаем каналы и папки из Telegram…':
 state.reader==='FloodWaitError'&&state.reader_retry_at?'Telegram запросил паузу. Продолжим после '+new Date(state.reader_retry_at*1000).toLocaleTimeString('ru'):'Ожидаем Telegram · '+state.reader
}
$('externalTab').onclick=()=>location.hash='sources'
$('trainingTab').onclick=()=>location.hash='training'
let authGeneration=0,authId=null,pollTimer,expireTimer
let qrBlob=null,qrSource=null
function hideQR(){
 clearTimeout(expireTimer)
 if(qrBlob)URL.revokeObjectURL(qrBlob)
 qrBlob=qrSource=null
 $('qrImage').hidden=true
 $('qrImage').removeAttribute('src')
}
function endAuth(){
 ++authGeneration;clearTimeout(pollTimer);hideQR()
 $('cloudPassword').value=''
 $('twoFactor').hidden=true
 const old=authId;authId=null
 if(old)request('telegram',{op:'cancel',attempt:old}).catch(()=>{})
}
$('authClose').onclick=()=>$('authBox').close()
$('authBox').onclose=endAuth
async function handshake(op,password){
 clearTimeout(pollTimer)
 const current=authGeneration
 try{
  const r=await request('telegram',{op,attempt:op==='start'?null:authId,password})
  if(current!==authGeneration||!$('authBox').open){
   if(op==='start'&&r.attempt)request('telegram',{op:'cancel',attempt:r.attempt}).catch(()=>{})
   return
  }
  authId=r.attempt
  const p=r.phase
  $('instructions').hidden=!['scanning','starting'].includes(p)
  $('again').hidden=true
  if(p!=='scanning')hideQR()
  if(p==='connected'){
   authId=null;$('authBox').close()
   await load('Telegram подключён')
   return
  }
  if(p==='password'){
   if($('twoFactor').hidden){$('twoFactor').hidden=false;$('cloudPassword').focus()}
   $('authStatus').textContent=r.retry?'Пароль не подошёл. Попробуйте ещё раз.':'Включена двухэтапная проверка.'
  }else{
   $('twoFactor').hidden=true
   if(p==='scanning'){
    const ttl=r.expires*1000-Date.now()
    if(ttl>0&&qrSource!==r.image){
     hideQR()
     qrSource=r.image
     let image=r.image
     if(remote){
      if(!r.image.startsWith('data:image/png;base64,'))throw Error('Ошибка QR-кода')
      const bytes=Uint8Array.from(atob(r.image.split(',')[1]),c=>c.charCodeAt(0))
      image=qrBlob=URL.createObjectURL(new Blob([bytes],{type:'image/png'}))
     }
     $('qrImage').src=image;$('qrImage').hidden=false
     expireTimer=setTimeout(hideQR,ttl)
    }
    $('authStatus').textContent=ttl>0?'Код обновится через '+Math.ceil(ttl/1000)+' с':'Обновляем код…'
   }else if(p==='starting'||p==='verifying'){
    $('authStatus').textContent=p==='starting'?'Получаем код…':'Проверяем пароль…'
   }else{
    $('authStatus').textContent=({expired:'Время входа истекло.',mismatch:'Откройте Telegram на ранее подключённом аккаунте.',limited:'Повторите через '+r.seconds+' с.'})[p]||'Не удалось подключиться к Telegram.'
    $('again').hidden=false;return
   }
  }
  pollTimer=setTimeout(()=>handshake('poll'),1000)
 }catch(e){
  if(current!==authGeneration)return
  endAuth();$('authStatus').textContent=e.message;$('again').hidden=false
 }
}
function beginLogin(){
 if(!$('authBox').open)$('authBox').showModal()
 $('authStatus').textContent='Подключаемся к Telegram…'
 $('instructions').hidden=false;$('again').hidden=true
 ++authGeneration;handshake('start')
}
$('connect').onclick=$('again').onclick=beginLogin
$('twoFactor').onsubmit=e=>{
 e.preventDefault();const value=$('cloudPassword').value
 $('cloudPassword').value='';$('twoFactor').hidden=true
 ++authGeneration;handshake('password',value)
}
function mergeCatalog(latest){
 // Telegram returns dialogs in activity order. Capture edits at response time by ID.
 const draft=[...selected].map(i=>[catalog[i][3],days.get(i)])
 const folderId=state.catalog.folders[folder-1]?.id
 const special=folderNames.length-folder
 const focus=document.activeElement?.dataset
 const peer=catalog[focus?.peer??focus?.day]?.[3]
 const offset=$('folders').scrollLeft
 Object.assign(state,latest)
 discardOldIcons()
 const index=rebuildCatalog(draft.map(([id])=>id))
 selected=new Set(draft.map(([id])=>index.get(id)))
 days.clear()
 for(const [id,day] of draft)if(day!==undefined)days.set(index.get(id),day)
 if(folderId!==undefined)folder=state.catalog.folders.findIndex(f=>f.id===folderId)+1
 else if(folder)folder=folderNames.length-special
 $('folders').scrollLeft=offset
 showSources()
 if(index.has(peer)){
  const attr=focus.day===undefined?'peer':'day'
  $('catalog').querySelector('[data-'+attr+'="'+index.get(peer)+'"]')?.focus({preventScroll:true})
 }
}
async function reloadCatalog(){
 if(catalogSync||!state.account)return
 const controller=catalogSync=new AbortController()
 const signal=controller.signal
 $('refresh').disabled=true
 $('reader').textContent='Обновляем каналы и папки в фоне…'
 try{
  await request('refresh',{},signal)
  let attempts=0
  while(!signal.aborted){
   const latest=await request('state?scope=catalog',null,signal)
   if(signal.aborted)return
   if(!latest.account){
    Object.assign(state,latest)
    $('connect').hidden=!state.qr_enabled;$('refresh').hidden=true
    inSources=false;readerStatus();return
   }
   if(latest.catalog){
    mergeCatalog(latest)
    $('reader').textContent='Список обновлён из Telegram'
    return
   }
   const retry=latest.reader_retry_at*1000-Date.now()
   if(!(retry>0)&&(!['loading','online','FloodWaitError'].includes(latest.reader)||++attempts>90)){
    throw Error('Попробуйте ещё раз.')
   }
   $('reader').textContent=retry>0?'Telegram запросил паузу до '+new Date(latest.reader_retry_at*1000).toLocaleTimeString('ru'):'Обновляем каналы и папки в фоне…'
   await new Promise(resolve=>setTimeout(resolve,Math.min(30000,Math.max(2000,retry||0))))
  }
 }catch(e){
  if(!signal.aborted)$('reader').textContent='Не удалось обновить список. '+e.message
 }finally{
  if(catalogSync===controller){catalogSync=null;$('refresh').disabled=false}
 }
}
function clearMedia(){
 closeShootMenu()
 clearTimeout(zoomTimer)
 cancelVote(false)
 resetGesture()
 generation++
 $('viewer').querySelectorAll('video').forEach(stopVideo)
 $('viewer').replaceChildren()
 $('frames').replaceChildren()
 $('zoom').close()
 $('large').replaceChildren()
 urls.forEach(x=>URL.revokeObjectURL(x));urls=[]
}
// Only the active slide receives a temporary same-origin playback grant.
// The small local MP4 stays available for instant starts and album thumbnails.
function stopVideo(video){
 if(!video)return
 video.pause()
 const clip=video.review
 if(!clip)return
 clip.controller?.abort()
 clip.controller=null
 clearTimeout(clip.timer)
 if(clip.streaming){
  clip.position=video.currentTime
  clip.streaming=false
  video.src=clip.preview
  video.load()
 }
}
async function openStream(video,slide){
 const clip=video.review
 if(!clip||clip.controller||clip.streaming||document.hidden||slide.hidden||!slide.isConnected)return
 const controller=clip.controller=new AbortController()
 const active=()=>!controller.signal.aborted&&slide.isConnected&&!slide.hidden&&!document.hidden
 const deadline=setTimeout(()=>controller.abort(),12000)
 try{
  const result=await request('clip/'+clip.key,null,controller.signal)
  if(!active())return
  if(result.pending){
   clip.note.textContent='Короткое превью · готовим видео'
   clip.timer=setTimeout(()=>openStream(video,slide),8000)
   return
  }
  if(!/^\/api\/play\/[a-f0-9]{32}$/.test(result.url))throw Error('stream')
  const time=s=>Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0')
  const cropped=result.source_seconds-result.seconds>0.15
  clip.note.textContent=cropped?'Первые '+time(result.seconds)+' из '+time(result.source_seconds):''
  const playing=!video.paused
  const position=clip.position||video.currentTime
  clip.position=0
  clip.streaming=true
  video.src=result.url
  if(position>0&&position<result.seconds)video.currentTime=position
  if(playing)video.play().catch(()=>{})
 }catch{
  if(clip.controller===controller){
   clip.note.textContent='Короткое превью · повторяем подключение'
   clip.timer=setTimeout(()=>openStream(video,slide),8000)
  }
 }finally{
  clearTimeout(deadline)
  if(clip.controller===controller)clip.controller=null
 }
}
function playSlide(slide){
 const video=slide?.querySelector('video')
 if(!video||slide.hidden||$('round').hidden)return
 if(document.hidden){video.dataset.resume='1';return}
 delete video.dataset.resume
 video.muted=true
 video.play().catch(()=>{}) // The paused overlay remains available if autoplay is blocked.
 openStream(video,slide)
}
function mountPlayer(video,label){
 const player=document.createElement('div')
 player.className='player'
 const icon=path=>'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+path+'"/></svg>'
 const play=icon('M6 4L19 12L6 20Z')
 const pause=icon('M8 5V19M16 5V19')
 const speaker='M3 9H7L12 5V19L7 15H3Z'
 const sound=icon(speaker+' M16 8Q20 12 16 16M19 5Q26 12 19 19')
 const silent=icon(speaker+' M16 10L21 15M21 10L16 15')
 player.innerHTML=`<button class="screen"><span>${play}</span></button>
 <div class="playbar">
  <button class="togglePlay"></button>
  <output aria-live="off"></output>
  <input aria-label="Позиция видео" type="range" min="0" value="0" step="0.05" disabled>
  <button class="sound"></button>
  <button class="wide" aria-label="На весь экран" title="На весь экран">${icon('M3 9V4H9M15 4H21V9M21 15V20H15M9 20H3V15')}</button>
 </div>`
 const screen=player.firstChild
 const [toggle,audio,wide]=player.querySelectorAll('.playbar button')
 const range=player.querySelector('input'),clock=player.querySelector('output')
 const stamp=s=>Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0')
 function syncTime(){
  const length=Number.isFinite(video.duration)?video.duration:0
  range.disabled=!length
  range.max=length
  range.value=video.currentTime
  clock.textContent=stamp(video.currentTime)+' / '+stamp(length)
  range.setAttribute('aria-valuetext',clock.textContent)
 }
 function syncPlay(){
  toggle.innerHTML=video.paused?play:pause
  toggle.title=video.paused?'Воспроизвести':'Пауза'
  for(const b of [screen,toggle])b.setAttribute('aria-label',toggle.title)
  screen.querySelector('span').hidden=!video.paused
 }
 function syncAudio(){
  audio.innerHTML=video.muted?silent:sound
  audio.title=video.muted?'Включить звук':'Выключить звук'
  audio.setAttribute('aria-label',audio.title)
 }
 video.controls=false
 video.loop=true
 video.muted=true
 screen.prepend(video)
 if(video.review)screen.append(video.review.note)
 bindSwipe(screen)
 screen.onclick=toggle.onclick=()=>{
  if(video.paused)video.play().catch(syncPlay)
  else video.pause()
 }
 audio.onclick=()=>{video.muted=!video.muted}
 range.oninput=()=>{video.currentTime=Number(range.value)}
 wide.hidden=!document.fullscreenEnabled&&!video.webkitEnterFullscreen
 wide.onclick=async()=>{
  try{
   if(document.fullscreenElement)await document.exitFullscreen()
   else if(document.fullscreenEnabled)await player.requestFullscreen()
   else video.webkitEnterFullscreen()
  }catch{notice('Браузер не разрешил полноэкранный просмотр.')}
 }
 player.onfullscreenchange=()=>{
  wide.title=document.fullscreenElement?'Выйти из полноэкранного режима':'На весь экран'
  wide.setAttribute('aria-label',wide.title)
 }
 video.onloadedmetadata=()=>{
  if(video.videoWidth>video.videoHeight){
   player.style.setProperty('--frameHeight',100*video.videoHeight/video.videoWidth+'cqw')
  }
 }
 video.onplay=video.onpause=syncPlay
 video.onvolumechange=syncAudio
 video.ontimeupdate=video.ondurationchange=syncTime
 syncPlay();syncAudio();syncTime()
 label.replaceWith(player)
 playSlide(player.parentElement)
}
// In-memory previews only. Reserve the maximum file size before each request.
const warmMedia=new Map(),warmActive=new Set()
const previewLimit=2500000
const smallDevice=navigator.deviceMemory<=2
const warmBudget=smallDevice?12000000:32000000
let warmPlan=[],lastVoteAt=0,voteMs=800,previewMs=400
function recordPace(){
 const now=performance.now()
 if(lastVoteAt){
  const elapsed=Math.min(5000,now-lastVoteAt)
  voteMs=0.55*voteMs+0.45*elapsed
 }
 lastVoteAt=now
}
function lookahead(){
 // Aim for several seconds of playback, increasing the lead on slow connections.
 return Math.min(16,Math.max(6,Math.ceil((4800+3*previewMs)/Math.max(150,voteMs))))
}
function trimWarm(keep=new Set()){
 warmPlan=[...keep]
 for(const [id,entry] of warmMedia)if(!keep.has(id)){
  entry.controller.abort()
  warmMedia.delete(id)
 }
}
function pumpWarm(){
 if(document.hidden||$('round').hidden||navigator.connection?.saveData)return
 let reserved=0
 for(const entry of warmMedia.values())reserved+=entry.bytes
 for(const id of warmPlan){
  if(warmActive.size>=(smallDevice?2:4)||reserved+previewLimit>warmBudget)return
  if(warmMedia.has(id))continue
  const controller=new AbortController()
  const entry={controller,bytes:previewLimit}
  reserved+=previewLimit
  warmMedia.set(id,entry)
  warmActive.add(entry)
  const started=performance.now()
  const timer=setTimeout(()=>controller.abort(),12000)
  entry.blob=(remote?remote.fetch('media/'+id,{signal:controller.signal,priority:'low'}):fetch('/api/media/'+id+'?warm=1',{
   headers:{Authorization:'Bearer '+key},signal:controller.signal,priority:'low',cache:'no-store'
  })).then(async r=>{
   if(!r.ok||Number(r.headers.get('Content-Length'))>previewLimit)return null
   const blob=await r.blob()
   if(!blob.size||blob.size>previewLimit)return null
   previewMs=0.75*previewMs+0.25*(performance.now()-started)
   return blob
  }).catch(()=>null).then(data=>{
   entry.bytes=data?.size||0
   return data
  }).finally(()=>{
   clearTimeout(timer)
   warmActive.delete(entry)
   pumpWarm()
  })
 }
}
function prefetch(){
 if(!state||document.hidden||$('round').hidden||!state.current||remote&&!remote.visible())return
 if(navigator.connection?.saveData){trimWarm();return}
 const posts=(state.upcoming||[]).slice(0,lookahead())
 // Give every post a first frame, even with several consecutive large albums.
 const ids=new Set(posts.filter(post=>!remote||!post.items[0].stream||post.items[0].seconds>0)
  .map(post=>post.items[0].key))
 for(const post of posts){
  for(const item of post.items.slice(1)){
   if(remote&&item.stream&&!item.seconds)continue
   if(ids.size>=24)break
   ids.add(item.key)
  }
 }
 trimWarm(ids)
 pumpWarm()
}
async function readMedia(item,gen,zoom){
 if(remote&&item.stream){
  const valid=()=>Number.isFinite(item.seconds)&&item.seconds>0&&
   Number.isFinite(item.source_seconds)&&item.source_seconds>=item.seconds-0.15
  if(!valid()){
   const fresh=await request('state?scope=round')
   if(gen!==generation||state.round!==fresh.round||identity(state.current)!==identity(fresh.current))throw Error()
   const current=fresh.current?.items.find(x=>x.key===item.key)
   if(current)Object.assign(item,current)
  }
  if(!valid())throw Error('Ожидаем видео')
 }
 if(zoom)warmPlan=warmPlan.filter(id=>id!==item.key)
 const entry=zoom&&warmMedia.get(item.key)
 if(entry){
  warmMedia.delete(item.key)
  const data=await entry.blob
  if(data)return data
 }
 if(gen!==generation)throw Error()
 const response=remote?await remote.fetch('media/'+item.key):await fetch('/api/media/'+item.key,{headers:{Authorization:'Bearer '+key}})
 if(!response.ok){
  if(remote&&response.status===404&&permitted('collection'))await request('restore-preview',{key:item.key})
  throw Error()
 }
 return response.blob()
}
async function media(item,container,{thumb,zoom=false}={}){
 const gen=generation
 container.dataset.ready='loading'
 voteControls()
 const label=document.createElement('small');label.textContent='Загрузка…';container.append(label)
 function failed(){
  if(gen!==generation||!container.isConnected)return
  container.dataset.ready='failed'
  voteControls()
  if(zoom&&!container.hidden)prefetch()
  label.textContent='Не удалось открыть файл. '
  const retry=document.createElement('button')
  retry.textContent='Повторить'
  retry.onclick=()=>{label.remove();media(item,container,{thumb,zoom})}
  label.append(retry)
  if(zoom)container.replaceChildren(label)
  if(thumb)thumb.textContent='!'
 }
 try{
  const data=await readMedia(item,gen,zoom)
  if(gen!==generation||!container.isConnected)return
  const fallback=item.kind==='video'||item.mime==='video/mp4'?'video/mp4':item.kind==='animation'?'image/gif':'image/jpeg'
  const type=['image/webp','video/mp4','image/gif','image/jpeg'].includes(data.type)?data.type:fallback
  const video=type==='video/mp4'
  const element=document.createElement(video?'video':'img')
  const url=URL.createObjectURL(data.slice(0,data.size,type))
  urls.push(url)
  element.setAttribute('aria-label','Вложение '+item.pos)
  if(video){element.controls=true;element.playsInline=true;element.preload='metadata'}
  if(zoom&&video&&item.stream&&remote&&item.source_seconds-item.seconds>0.15){
   const time=s=>Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0')
   const note=document.createElement('small')
   note.className='clipNote'
   note.textContent='Первые '+time(item.seconds)+' из '+time(item.source_seconds)
   container.append(note)
  }
  if(zoom&&video&&item.stream&&!remote){
   const note=document.createElement('small')
   note.className='clipNote'
   note.textContent='Загружаем видео…'
   element.review={key:item.key,preview:url,note}
  }
  element.onerror=()=>{
   if(gen!==generation||!container.isConnected)return
   if(element.review?.streaming){
    const clip=element.review
    const muted=element.muted
    stopVideo(element)
    clip.note.textContent='Короткое превью · повторяем подключение'
    if(!container.hidden&&!document.hidden){
     element.muted=muted
     element.play().catch(()=>{})
     clip.timer=setTimeout(()=>openStream(element,container),8000)
    }
    return
   }
   stopVideo(element)
   element.replaceWith(label);failed()
  }
  if(zoom){
   element.draggable=false
   element.addEventListener(video&&remote?'loadeddata':video?'loadedmetadata':'load',()=>{
    if(gen!==generation||!container.isConnected)return
    container.dataset.ready='true'
    voteControls()
    if(!container.hidden)prefetch()
   },{once:true})
  }
  element.src=url
  if(thumb){
   const mini=element.cloneNode()
   if(video){mini.controls=false;mini.muted=true;mini.preload='auto'}
   thumb.replaceChildren(mini)
  }
  if(zoom&&video)mountPlayer(element,label)
  else if(zoom){
   const b=document.createElement('button');b.className='expand';b.append(element)
   b.setAttribute('aria-label','Увеличить фото')
   bindSwipe(b)
   if(thumb)bindShoot(b,[...$('viewer').children].indexOf(container))
   b.onclick=e=>{
    if(thumb&&pendingVote)return
    const enlarge=()=>{
     if(!b.isConnected||container.hidden||$('grid').inert)return
     cancelVote()
     $('large').replaceChildren(element.cloneNode())
     $('zoom').showModal()
    }
    // Only an album photo needs time to distinguish a mouse double-click.
    clearTimeout(zoomTimer)
    if(!thumb||!e.detail)enlarge()
    else if(e.detail===1)zoomTimer=setTimeout(enlarge,400)
   }
   label.replaceWith(b)
  }else label.replaceWith(element)
 }catch{failed()}
}
$('close').onclick=()=>$('zoom').close()
const shootName=x=>x==='?'?'Неясно':x==='-'?'Отдельно':'Серия '+x
const shootModes=['?','-',...'ABCDEFGHIJ']
const shootMenu=$('shootMenu')
let zoomTimer,shootTarget
for(const x of shootModes){
 $('series').add(new Option(shootName(x),x))
 const option=document.createElement('button')
 option.type='button'
 option.tabIndex=-1
 option.value=x
 option.textContent=shootName(x)
 option.setAttribute('role','menuitemradio')
 option.onclick=()=>{
  if(!shootTarget)return
  const {index}=shootTarget
  closeShootMenu(true)
  setShoot(index,x)
 }
 shootMenu.append(option)
}
const choices=[...document.querySelectorAll('#grid [data-vote]')]
let draft
let waitTimer,waitRequest
function stopWaiting(){
 clearTimeout(waitTimer)
 waitRequest?.abort()
 waitRequest=null
 $('prepRetry').disabled=false
}
function waitingHere(){
 return state&&location.hash==='#round'&&!document.hidden&&!$('round').hidden&&
  !state.current&&!draft
}
function scheduleWait(){
 clearTimeout(waitTimer)
 if(waitingHere())waitTimer=setTimeout(pollRound,5000)
}
async function pollRound(){
 if(!waitingHere()||waitRequest)return
 if(loading||saving){scheduleWait();return}
 const controller=new AbortController()
 waitRequest=controller
 $('prepRetry').disabled=true
 const timeout=setTimeout(()=>controller.abort(),15000)
 try{
  const fresh=await request('state?scope=round',null,controller.signal)
  if(waitRequest!==controller||!waitingHere())return
  if(fresh.round!==state.round){
   if(state.reviewed>=state.round_limit||state.progress?.can_shrink){
    const result=await request('state',null,controller.signal)
    if(waitRequest===controller&&waitingHere())showResults(result,'#round')
   }else await load('Раунд изменился')
   return
  }
  Object.assign(state,{waiting:null,progress:null},fresh)
  round()
  if(state.current){
   $('status').textContent='Пост готов к сверке'
   positionReview()
  }
 }catch{
  if(waitRequest===controller&&waitingHere()){
   $('prepError').textContent='Нет связи с панелью. Показаны последние данные. Повторим автоматически.'
  }
 }finally{
  clearTimeout(timeout)
  if(waitRequest===controller){
   waitRequest=null
   $('prepRetry').disabled=false
   scheduleWait()
  }
 }
}
$('prepRetry').onclick=pollRound
document.addEventListener('visibilitychange',()=>{
 if(document.hidden)stopWaiting()
 else if(waitingHere())pollRound()
})
const waitingForAudit=p=>p?.audit||(p?.can_shrink&&p.total==null)
function renderPreparation(w){
 const remaining=state.round_limit-state.reviewed
 const prog=state.progress
 if(waitingForAudit(prog)){
  $('prepTitle').textContent='Мини-сверка · доступные посты оценены'
  $('prepNote').textContent='Можно завершить раунд сейчас или дождаться новых постов.'
  for(const id of ['modelMeter','fitList','forecastCaption','forecastBar','prepWhy','previousRound'])$(id).hidden=true
  $('queueCount').parentElement.hidden=true
  $('fitNote').textContent=$('prepError').textContent=''
  $('prepTime').textContent='Автообновление каждые 5 с'
  $('prepRetry').disabled=false
  return
 }
 const confirmed=state.panel.length>0
 const missing=!w.sources&&!w.queued
 const paused=w.mode==='paused'
 const running=w.mode==='running'&&w.online&&w.reported
 const title=missing?'Выберите источники':paused?'Обработка приостановлена':
  w.mode==='inventory'?'Идёт инвентаризация':!w.online?'Ждём подключения ПК':
  running&&w.blocked?'Ожидаем ML Hub':!w.queued?'Ждём новые посты':
  'Готовим прогнозы для фото и видео'
 if($('prepTitle').textContent!==title)$('prepTitle').textContent=title
 $('prepNote').textContent=missing?'Подключите каналы для новых постов.':
  paused?'Продолжить обработку можно в разделе «Поток».':
  'Пост откроется сам, когда для него будут готовы прогнозы всех моделей.'
 const meter=(name,value,max)=>{
  $(name+'Count').textContent=value+' из '+max
  $(name+'Bar').max=Math.max(1,max)
  $(name+'Bar').value=value
 }
 $('modelMeter').hidden=!w.models
 const reused=w.reused||0
 $('modelCaption').textContent=confirmed?'Модели раунда подтверждены':
  reused?'Модели для расчёта прогнозов':w.labels?'Модели, которые учли все оценки':'Модели обучены на истории'
 meter('model',confirmed?w.models:w.trained+reused,w.models)
 const fitNote=[]
 if(!confirmed&&w.models){
  if(reused)fitNote.push('С прежними весами — '+reused+'. Порог дообучения — '+w.fit_every+' новых оценок.')
  if(w.labels&&!reused)fitNote.push('Оценённых постов — '+w.labels+'.')
  if(w.report_time)fitNote.push('Отчёт ПК в '+new Date(w.report_time*1000).toLocaleTimeString('ru'))
 }
 $('fitNote').textContent=fitNote.join(' ')
 $('queueCount').parentElement.hidden=false
 $('queueCount').textContent=w.queued+' из '+remaining
 meter('forecast',w.scored,w.queued)
 $('forecastCaption').hidden=!w.queued
 $('forecastBar').hidden=!w.queued
 const reasons=[]
 if(w.failed)reasons.push('Не удалось обработать вложения ('+w.failed+'). В разделе «Поток» нажмите «Повторить».')
 if(!missing&&!paused){
  if(!w.online)reasons.push('Нет связи с обработчиком на ПК.')
  else if(!w.reported)reasons.push('Ждём свежий отчёт с ПК.')
  else if(running){
   if(w.blocked)reasons.push(w.blocked)
   else{
    for(const code of w.reasons)reasons.push(waitReasons[code]||'Ожидание ресурсов ML Hub')
    if(w.pending)reasons.push('Проверьте допуски в ML Hub')
   }
   if(w.delayed)reasons.push('Отложено '+w.delayed+' '+pluralFiles(w.delayed))
  }
 }
 $('fitList').hidden=!prog||confirmed||!w.fits?.length
 if(prog){
  const finishing=remaining<=0
  if(running&&!w.blocked&&!missing){
   $('prepTitle').textContent=!confirmed?'Дообучаем модели':w.queued?'Готовим фото и видео':'Ждём новые посты'
   $('prepNote').textContent=!confirmed?'Следующий раунд откроется, когда все модели учтут ваши оценки.':
    'Пост появится, как только будут готовы все его вложения.'
  }
  if(!running||w.blocked)$('prepNote').textContent=finishing?'Оценки сохранены. Ждём оставшиеся прогнозы.':
   'Сверка продолжится после восстановления обработки.'
  if(!confirmed){
   $('modelCaption').textContent='Обновлено моделей'
   meter('model',w.trained,w.models)
   $('fitList').replaceChildren(...(w.fits||[]).map(m=>{
    const el=document.createElement('span')
    el.className=m.done?'fitted':''
    el.textContent=(m.done?'✓ ':'○ ')+m.name
    return el
   }))
  }
  $('forecastCaption').hidden=$('forecastBar').hidden=!confirmed
  if(confirmed&&!finishing)meter('forecast',prog.done,prog.total)
  if(finishing){
   $('modelMeter').hidden=true
   $('forecastCaption').hidden=$('forecastBar').hidden=false
   meter('forecast',prog.done,prog.total)
   const left=Math.max(0,prog.total-prog.done)
   if(running&&!w.blocked&&!missing){
    $('prepTitle').textContent=left?'Завершаем прогнозы раунда':'Сравниваем прогнозы с оценками'
    $('prepNote').textContent='Оценки сохранены. '+(left?'Осталось прогнозов — '+left+'. ':'')+
     'Затем откроются итоги и начнётся дообучение.'
   }
  }
  $('queueCount').textContent=prog.ahead+' из '+prog.target
 }
 $('forecastText').textContent=prog?'Прогнозы моделей':'Постов с прогнозом хотя бы одной модели'
 $('queueCount').parentElement.firstChild.textContent=prog?'Готово постов в запасе':'Постов в очереди'
 $('prepReason').textContent=[...new Set(reasons)].join(' · ')
 $('prepWhy').hidden=!missing&&!paused&&!reasons.length&&w.mode!=='inventory'
 $('prepDetails').hidden=missing
 $('prepSources').hidden=!missing
 $('prepError').textContent=''
 $('prepTime').textContent='Автообновление каждые 5 с'
 $('prepRetry').disabled=false
 const prev=w.previous
 $('previousRound').hidden=!prev
 if(prev){
  $('previousTitle').textContent='Итоги раунда '+prev.round
  $('previousCount').textContent='Постов — '+prev.posts+' · Вложений — '+(prev.yes+prev.no+prev.skip)
  $('prevYes').textContent=prev.yes
  $('prevNo').textContent=prev.no
  $('prevSkip').textContent=prev.skip
 }
}
function round(){
 stopWaiting()
 const p=state.current
 const full=state.reviewed>=state.round_limit
 $('roundInfo').textContent='Раунд '+state.round+(state.panel.length?' · Моделей '+state.panel.length:'')
 countVotes()
 const preparing=!p&&(full||!!state.waiting)
 $('roundWait').hidden=!preparing
 $('grid').hidden=!p;$('emptyRound').hidden=!!p||preparing
 if(!p){
  trimWarm()
  draft=null
  if(full&&(!state.progress||!state.waiting)){
   // An incomplete response after the last vote must never terminate the poll loop.
   $('prepTitle').textContent='Все оценки сохранены'
   $('prepNote').textContent='Получаем состояние прогнозов. Итоги откроются автоматически.'
   for(const id of ['modelMeter','fitList','prepWhy','previousRound'])$(id).hidden=true
   $('fitNote').textContent=''
   $('queueCount').parentElement.hidden=true
   $('forecastCaption').hidden=$('forecastBar').hidden=false
   $('forecastText').textContent='Завершение раунда'
   $('forecastCount').textContent=''
   $('forecastBar').removeAttribute('value')
   $('prepTime').textContent='Автообновление каждые 5 с'
   $('prepError').textContent=''
  }else if(preparing)renderPreparation(state.waiting)
  scheduleWait()
  $('emptyRound').textContent=preparing?'':'Нет новых работ для сверки.'
  return
 }
 const solo=p.items.length===1
 $('browse').hidden=$('frames').hidden=$('shoot').hidden=solo
 const token=JSON.stringify([state.round,p.id,p.revision,p.items.map(x=>x.key)])
 if(draft?.token!==token){
  draft=savedDrafts.get(token)||{token,index:0,votes:p.items.map(()=>null),groups:solo?['-']:[...p.groups],undo:null}
  savedDrafts.delete(token)
 }
 p.items.forEach((item,i)=>{
  const slide=document.createElement('div')
  slide.hidden=true;$('viewer').append(slide)
  let thumb=null
  if(!solo){
   const frame=document.createElement('button')
   frame.innerHTML='<span aria-hidden="true"></span><small aria-hidden="true"></small>'
   thumb=frame.firstChild
   if(item.kind!=='photo')frame.className='motion'
   frame.onclick=()=>{if(!pendingVote)showFrame(i)}
   bindShoot(frame,i)
   $('frames').append(frame)
  }
  media(item,slide,{thumb,zoom:true})
 })
 showFrame(draft.index)
}
function showFrame(index){
 clearTimeout(zoomTimer)
 closeShootMenu()
 if(lastReview()?.intent&&draft.index!==index)return
 const {votes,groups,undo}=draft
 const count=votes.length
 if(index<0||index>=count)return
 cancelVote(false)
 resetGesture()
 const changed=index!==draft.index
 if(changed)stopVideo(currentSlide().querySelector('video'))
 draft.index=index
 voteControls()
 const kind=state.current.items[index].kind
 $('position').textContent=({photo:'Фото',video:'Видео',animation:'GIF'}[kind]||'Вложение')+' '+(index+1)+' из '+count
 $('series').value=groups[index]
 for(const [id,name,group] of [['allDifferent','Все разные','-'],['allSame','Одна серия','A']]){
  const revert=undo?.group===group
  $(id).textContent=revert?'Отменить':name
  $(id).setAttribute('aria-label',revert?'Отменить «'+name+'»':name+' для всего альбома')
  $(id).title=revert?'Вернуть прежние съёмки':group==='A'?'Весь альбом в серию A':'Каждое вложение отдельно'
 }
 $('progress').textContent=count>1?'Осталось оценить '+votes.filter(x=>x===null).length+' из '+count:''
 choices.forEach(b=>b.setAttribute('aria-pressed',votes[index]===Number(b.dataset.vote)))
 for(let i=0;i<count;i++){
  $('viewer').children[i].hidden=i!==index
  if(count===1)continue
  const frame=$('frames').children[i],v=votes[i]
  const vote=v===null?'Без оценки':v===1?'Да':v===-1?'Нет':'Пропуск'
  frame.setAttribute('aria-current',i===index)
  frame.setAttribute('aria-label','Вложение '+(i+1)+', '+shootName(groups[i])+', '+vote)
  frame.title=frame.getAttribute('aria-label')+'\nПравая кнопка — выбрать съёмку. Двойной клик — следующая.'
  frame.classList.toggle('sameShoot',i!==index&&groups[i]===groups[index]&&/^[A-J]$/.test(groups[i]))
  frame.dataset.mark=v
  frame.lastChild.textContent=(i+1)+' · '+(groups[i]==='-'?'—':groups[i])
 }
 if(changed)playSlide(currentSlide())
 if(currentSlide()?.dataset.ready==='true')prefetch()
}
let pendingVote=null,gesture=null,saving=false,loading=0
$('fast').checked=sessionStorage.getItem('fastReview')!=='off'
const currentSlide=()=>$('viewer').children[draft.index]
function voteControls(){
 if(!draft||$('round').hidden)return
 const fast=$('fast').checked
 const slide=currentSlide()
 const ready=slide?.dataset.ready==='true'
 const sent=draft.sent||draft.conflict
 const waiting=!!pendingVote||!!lastReview()?.intent
 for(const b of choices){
  const skipError=slide?.dataset.ready==='failed'&&b.dataset.vote==='0'
  b.disabled=(!ready&&!skipError)||waiting||sent||!!loading||saving
 }
 $('series').disabled=$('allSame').disabled=$('allDifferent').disabled=!!sent||waiting
 $('cancelVote').hidden=!(pendingVote||undoable())
 $('voteKeys').hidden=!$('cancelVote').hidden
 $('fast').disabled=waiting||sent||!!lastReview()
 $('save').disabled=!!lastReview()
 $('save').hidden=fast&&!draft.failed&&!draft.deferred&&!sent
 $('save').textContent=draft.conflict?'Обновить сверку':sent?'Загрузить следующий пост':'Сохранить и продолжить'
 const surface=slide?.querySelector('.expand,.screen')
 const hint=draft.conflict?'Сверка изменилась. Обновите пост перед продолжением.':
  sent?'Оценки сохранены. Загрузите следующий пост.':
  saving?'Сохраняем оценки…':
  lastReview()?.released?'Сохраняем ответы…':
  lastReview()?'Предыдущую оценку можно отменить · Esc':
  waiting?'Сохраняем через секунду. Esc — отменить.':
  draft.deferred?'Ответ в черновике. Проверьте и сохраните пост.':
  draft.failed?'Не удалось сохранить. Проверьте оценки и повторите.':
  slide?.dataset.ready==='failed'?'Повторите загрузку или пропустите вложение.':
  !fast?(surface&&draft.votes.length>1?'Свайп листает кадры. ':'')+'Сохраните оценки вручную.':
  (surface?'Свайп влево — нет, вправо — да.':'')
 if($('voteHint').textContent!==hint)$('voteHint').textContent=hint
}
function cancelVote(redraw=true){
 if(!pendingVote)return
 clearTimeout(pendingVote.timer)
 draft.votes[pendingVote.index]=pendingVote.was
 pendingVote=null
 if(redraw)showFrame(draft.index)
}
// Keep UI transitions local. Only the verified head can be submitted.
const reviewQueue=[],savedDrafts=new Map()
const lastReview=()=>reviewQueue.at(-1)
function reviewData(){
 return {id:state.current.id,revision:state.current.revision,round:state.round,
  votes:[...draft.votes],groups:[...draft.groups]}
}
function identity(post){
 return post&&JSON.stringify([post.id,post.revision,post.items.map(i=>i.key)])
}
function repaint(){
 if(!$('round').hidden){clearMedia();round()}
}
function undoable(){
 return lastReview()&&!lastReview().released
}
function restorePrevious(old){
 Object.assign(state,old.previous)
 draft=old.draft
 $('reload').disabled=!!lastReview()
 repaint()
}
function undoTransition(){
 if(!undoable()){cancelVote();return}
 if(draft.deferred)keepDraft(draft)
 const old=reviewQueue.pop()
 clearTimeout(old.timer)
 old.draft.votes[old.draft.index]=old.was
 restorePrevious(old)
}
function advance(was){
 const previous={current:state.current,upcoming:state.upcoming}
 reviewQueue.push({previous,draft,was,payload:reviewData(),timer:setTimeout(commitPrevious,850)})
 state.current=state.upcoming[0]
 state.upcoming=state.upcoming.slice(1)
 $('reload').disabled=true
 notice('')
 repaint()
}
function applyRound(fresh){
 Object.assign(state,{waiting:null,progress:null,upcoming:[]},fresh)
 invalidate()
}
function countVotes(){
 $('roundCount').textContent='Проверено постов · '+state.reviewed+' из '+state.round_limit
 $('roundBar').max=state.round_limit
 $('roundBar').value=state.reviewed
 const p=state.progress
 $('roundStats').hidden=!p||waitingForAudit(p)||(!state.current&&!p.active)
 if(!$('roundStats').hidden)$('roundStats').textContent='Прогнозы '+p.done+' из '+p.total+' · В запасе '+p.ahead+' из '+p.target+' постов'+
  (p.active?' · Активный выбор · Готово кандидатов '+p.pool_ready+' из '+p.pool:'')
 $('shrink').hidden=!p?.can_shrink||!permitted('collection')
 $('activeLearning').disabled=!permitted('delivery')||!p||waitingForAudit(p)||state.reviewed>0
}
action('shrink',async()=>{
 const number=state.round
 if(!permitted('collection')||!state.progress?.can_shrink||!confirm('Завершить раунд '+number+' по '+state.reviewed+' оценённым постам?'))return
 stopWaiting()
 try{
  await request('shrink',{round:number})
  const fresh=await request('state')
  if(state.round===number)showResults(fresh,'#round')
 }finally{scheduleWait()}
})
function commitPrevious(){
 const last=lastReview()
 if(!last)return
 clearTimeout(last.timer)
 last.released=true
 flushReviews()
}
function keepDraft(item){
 if(!item||item.sent)return
 item.deferred=true
 savedDrafts.set(item.token,item)
 if(savedDrafts.size>50)savedDrafts.delete(savedDrafts.keys().next().value)
}
function suspendReviews(intent){
 if(intent)draft.votes[intent.index]=intent.value
 if(draft&&(draft.deferred||draft.votes.some(v=>v!==null)||
    draft.groups.some((g,i)=>g!==state.current.groups[i])))keepDraft(draft)
 $('reload').disabled=false
 for(const item of reviewQueue.splice(0)){
  clearTimeout(item.timer)
  keepDraft(item.draft)
 }
}
function resumeIntent({index,value}){
 const choice=choices.find(b=>Number(b.dataset.vote)===value)
 if(index===draft.index&&!$('round').hidden&&!document.hidden&&!$('zoom').open&&!choice.disabled){
  rate(value)
 }else{
  draft.votes[index]=value
  draft.deferred=true
  if(!$('round').hidden)showFrame(draft.index)
 }
}
async function flushReviews(){
 const old=reviewQueue[0]
 if(!old?.released||old.sending)return
 old.sending=true
 voteControls()
 let fresh
 try{
  const reply=await request('review',old.payload)
  old.draft.sent=true
  fresh=reply.review_state||await request('state?scope=round')
 }catch(err){
  if(reviewQueue[0]!==old)return
  const intent=lastReview().intent
  reviewQueue.shift()
  suspendReviews(intent)
  old.draft.failed=true
  if(!old.draft.sent&&err.status===409)old.draft.conflict=true
  restorePrevious(old)
  notice(err.message+(savedDrafts.size?' Следующие ответы остались в черновиках.':''))
  return
 }
 if(reviewQueue[0]!==old)return
 reviewQueue.shift()
 $('reload').disabled=!!lastReview()
 if(fresh.round!==old.payload.round){
  suspendReviews()
  finishAcknowledged()
  return
 }
 const cards=[fresh.current,...(fresh.upcoming||[])]
 const shown=[...reviewQueue.map(x=>x.previous.current),state.current]
 if(shown.some((p,i)=>identity(cards[i])!==identity(p))){
  suspendReviews(lastReview()?.intent||old.intent)
  applyRound(fresh)
  draft=null
  repaint()
  if(!$('round').hidden)notice('Очередь изменилась. Проверьте текущий пост.')
  return
 }
 // The server cursor advances only after acknowledgement. Keep local undo
 // snapshots aligned with any newly available posts beyond the visible one.
 reviewQueue.forEach((item,i)=>{item.previous.upcoming=cards.slice(i+1)})
 applyRound({...fresh,current:cards[reviewQueue.length],upcoming:cards.slice(reviewQueue.length+1)})
 countVotes()
 prefetch()
 // Free one slot per acknowledgement. A burst should never need to wait
 // for the entire queue to drain before the next card can open.
 const tail=lastReview()
 const intent=old.intent||(state.upcoming.length&&tail?.intent)
 if(intent&&tail)delete tail.intent
 voteControls()
 if(intent)resumeIntent(intent)
 if(lastReview())flushReviews()
}
$('cancelVote').onclick=undoTransition
window.addEventListener('beforeunload',e=>{
 if(lastReview()||saving){e.preventDefault();e.returnValue=true}
})
document.addEventListener('visibilitychange',()=>{
 if(!draft||$('round').hidden)return
 const v=currentSlide()?.querySelector('video')
 if(document.hidden){
  trimWarm()
  if(lastReview())commitPrevious()
  resetGesture()
  cancelVote()
  if(v&&!v.paused)v.dataset.resume='1'
  stopVideo(v)
 }else{
  prefetch()
  if(v?.dataset.resume){delete v.dataset.resume;playSlide(currentSlide())}
  else if(v?.review)openStream(v,currentSlide())
 }
})
$('fast').onchange=()=>{
 sessionStorage.setItem('fastReview',$('fast').checked?'on':'off')
 voteControls()
}
function rate(value){
 const b=choices.find(b=>Number(b.dataset.vote)===value)
 if(!draft||b.disabled||$('grid').inert||$('round').hidden||$('zoom').open||document.hidden)return
 recordPace()
 const {index,votes}=draft
 if(lastReview()){
  const finishes=votes.every((v,i)=>i===index||v!==null)
  if(finishes&&(!state.upcoming?.length||reviewQueue.length>=6)){
   lastReview().intent={value,index}
   voteControls()
   commitPrevious()
   return
  }
  commitPrevious()
 }
 const was=votes[index]
 votes[index]=value
 if(!$('fast').checked||draft.failed||draft.deferred){showFrame(index);return}
 const next=votes.indexOf(null,index+1)
 if(votes.includes(null)){showFrame(next<0?votes.indexOf(null):next);return}
 if(state.upcoming?.length){advance(was);return}
 showFrame(index)
 pendingVote={index,was,timer:setTimeout(()=>{
  if(document.hidden||location.hash!=='#round'){cancelVote();return}
  pendingVote=null
  saveReview()
 },1000)}
 voteControls()
}
let lastPress=-Infinity
for(const b of choices)b.onclick=e=>{
 if($('fast').checked&&e.detail>1&&e.timeStamp-lastPress<240)return
 lastPress=e.timeStamp
 rate(Number(b.dataset.vote))
}
function setShoot(index,value){
 if(!draft||$('series').disabled||$('grid').inert||draft.groups.length<2)return
 draft.groups[index]=value
 draft.undo=null
 showFrame(draft.index)
}
$('series').onchange=e=>setShoot(draft.index,e.target.value)
function closeShootMenu(restore=false){
 if(!shootTarget)return
 const {button}=shootTarget
 shootMenu.hidePopover()
 if(restore)button.focus({preventScroll:true})
}
shootMenu.onbeforetoggle=e=>{
 if(e.newState==='closed')shootTarget=null
}
function bindShoot(button,index){
 button.setAttribute('aria-haspopup','menu')
 button.oncontextmenu=e=>{
  e.preventDefault()
  if($('series').disabled||$('grid').inert)return
  clearTimeout(zoomTimer)
  closeShootMenu()
  shootTarget={button,index}
  $('shootTitle').textContent='Съёмка · Вложение '+(index+1)
  for(const opt of shootMenu.querySelectorAll('button')){
   opt.setAttribute('aria-checked',opt.value===draft.groups[index])
  }
  shootMenu.showPopover()
  const rect=button.getBoundingClientRect()
  const x=e.clientX||rect.left,y=e.clientY||rect.bottom
  const {offsetWidth:w,offsetHeight:h}=shootMenu
  shootMenu.style.left=Math.max(8,Math.min(x,innerWidth-w-8))+'px'
  shootMenu.style.top=Math.max(8,Math.min(y,innerHeight-h-8))+'px'
  shootMenu.querySelector('[aria-checked=true]').focus({preventScroll:true})
 }
 button.ondblclick=e=>{
  if(e.button!==0)return
  clearTimeout(zoomTimer)
  const next=shootModes.indexOf(draft.groups[index])+1
  setShoot(index,shootModes[next%shootModes.length])
 }
}
shootMenu.onkeydown=e=>{
 e.stopPropagation()
 if(e.key==='Tab'||e.key==='Escape'){
  if(e.key==='Escape')e.preventDefault()
  closeShootMenu(true)
  return
 }
 const options=[...shootMenu.querySelectorAll('button')]
 const i=options.indexOf(e.target),n=options.length
 const step={ArrowLeft:-1,ArrowRight:1,ArrowUp:-2,ArrowDown:2,Home:-i,End:n-i-1}[e.key]
 if(typeof step==='number'){
  e.preventDefault()
  options[(i+step+n)%n].focus()
 }
}
window.addEventListener('resize',()=>closeShootMenu())
function groupAlbum(group){
 if(draft.undo?.group===group){draft.groups=draft.undo.groups;draft.undo=null}
 else{draft.undo={groups:draft.groups,group};draft.groups=draft.groups.map(()=>group)}
 showFrame(draft.index)
}
$('allDifferent').onclick=()=>groupAlbum('-')
$('allSame').onclick=()=>groupAlbum('A')
document.addEventListener('keydown',e=>{
 if(!draft||document.fullscreenElement||$('grid').inert||$('round').hidden||$('zoom').open||e.altKey||e.ctrlKey||e.metaKey||e.shiftKey)return
 if(e.key==='Escape'&&(pendingVote||undoable())){undoTransition();return}
 if(lastReview()?.intent||pendingVote)return
 if(e.repeat&&(e.key==='Enter'||e.key===' ')&&e.target.closest('#grid button'))e.preventDefault()
 if(e.target.closest('select,input,textarea,video,dialog,[contenteditable]'))return
 if(e.key==='ArrowRight'||e.key==='ArrowLeft'){
  e.preventDefault()
  showFrame(draft.index+(e.key==='ArrowRight'?1:-1))
 }else if(['1','2','3'].includes(e.key)&&!e.repeat){
  e.preventDefault()
  rate(Number(e.key)-2)
 }
})
function resetGesture(){
 if(gesture)gesture.button.style.removeProperty('transform')
 gesture=null
 delete $('viewer').dataset.swipe
}
function bindSwipe(button){
 let dragged=false
 button.addEventListener('pointerdown',e=>{
  if(document.fullscreenElement||!e.isPrimary||e.button!==0||pendingVote){resetGesture();return}
  dragged=false
  gesture={button,id:e.pointerId,x:e.clientX,y:e.clientY}
  button.setPointerCapture(e.pointerId)
 })
 function direction(e){
  if(gesture?.button!==button||gesture.id!==e.pointerId)return 0
  const dx=e.clientX-gesture.x,dy=e.clientY-gesture.y
  if(Math.hypot(dx,dy)>10)dragged=true
  return Math.abs(dx)>=64&&Math.abs(dx)>Math.abs(dy)*1.5?Math.sign(dx):0
 }
 button.onpointermove=e=>{
  const d=direction(e)
  if(gesture?.button===button&&dragged&&!matchMedia('(prefers-reduced-motion: reduce)').matches){
   const dx=Math.max(-140,Math.min(140,e.clientX-gesture.x))
   const shift=Math.abs(dx)>Math.abs(e.clientY-gesture.y)?dx:0
   button.style.transform='translateX('+shift*.52+'px) rotate('+shift*.028+'deg)'
  }
  if(d&&$('fast').checked)$('viewer').dataset.swipe=d>0?'Да':'Нет'
  else delete $('viewer').dataset.swipe
 }
 button.onpointerup=e=>{
  const d=direction(e)
  resetGesture()
  if(!d)return
  if($('fast').checked)rate(d)
  else showFrame(draft.index-d)
 }
 button.onlostpointercapture=button.onpointercancel=resetGesture
 button.addEventListener('click',e=>{
  if(dragged&&e.detail){e.preventDefault();e.stopImmediatePropagation()}
 },true)
}
document.addEventListener('pointerdown',e=>{
 clearTimeout(zoomTimer)
 if(!e.isPrimary)resetGesture()
},true)
function finishAcknowledged(){
 // The final vote is durable. Never leave the last card on screen if results fail to load.
 draft=null
 applyRound({current:null,reviewed:state.round_limit})
 if(!$('round').hidden){
  clearMedia()
  round()
  setTimeout(pollRound,0)
 }
}
async function saveReview(){
 if(!draft||saving||loading||pendingVote||lastReview())return
 const {votes,groups}=draft
 const missing=votes.indexOf(null)
 if(missing!==-1){
  showFrame(missing)
  choices[0].focus()
  notice('Отметьте вложение '+(missing+1)+' или выберите «Пропустить».')
  return
 }
 saving=true
 $('grid').inert=true
 $('reload').disabled=true
 notice('')
 voteControls()
 try{
  let reply
  if(!draft.sent&&!draft.conflict){
   reply=await request('review',reviewData())
   draft.sent=true
  }
  const fresh=reply?.review_state||await request('state?scope=round')
  if(fresh.round!==state.round){
   finishAcknowledged()
   return
  }
  applyRound(fresh)
  draft=null
  if(!$('round').hidden){clearMedia();round()}
  $('status').textContent=state.reviewed>=state.round_limit?'Оценки раунда сохранены':'Сверка обновлена. Публикаций нет.'
 }catch(err){
  if(draft){
   draft.failed=true
   if(!draft.sent&&err.status===409)draft.conflict=true
  }
  notice(err.message)
 }finally{
  saving=false
  $('grid').inert=false
  $('reload').disabled=false
  voteControls()
 }
}
$('save').onclick=saveReview
$('previousRound').querySelector('a').onclick=()=>metrics()
function showResults(fresh,origin){
 savedDrafts.clear()
 draft=null
 for(const key of ['round_limit','round','panel','current','reviewed','total','waiting','progress','upcoming','metrics','last_result','versions','selection','active_learning','automation','quality']){
  state[key]=fresh[key]
 }
 modelOptions($('model').value)
 metrics()
 invalidate()
 if(location.hash!==origin){
  if(!$('round').hidden){clearMedia();round()}
  return
 }
 history.replaceState(null,'','#quality')
 view()
 $('resultTitle').focus({preventScroll:true})
}
function resultProgress(){
 const p=state.progress,w=state.waiting,ready=!!state.panel?.length
 $('nextFit').hidden=!p||waitingForAudit(p)
 if($('nextFit').hidden)return
 const n=ready?state.panel.length:w?.models||0
 const count=ready?n:w?.trained||0
 $('nextFit').classList.toggle('ready',ready)
 $('nextTitle').textContent=ready?'Модели готовы к раунду '+state.round:'Дообучение перед раундом '+state.round
 $('nextCount').textContent=count+' из '+n
 $('nextBar').max=Math.max(1,n)
 $('nextBar').value=count
 $('nextDetails').textContent=w?.blocked||(!ready&&w&&!w.online?'Нет связи с ПК':
  'Подготовлено постов в раунде — '+p.prepared+' · В запасе — '+p.ahead)
}
async function updateProgress(){
 if(!state?.progress||document.hidden||saving||loading||lastReview()||remote&&!remote.visible())return
 const page=location.hash,roundId=state.round
 if(page==='#round'?!state.current:page!=='#quality'||state.panel?.length)return
 try{
  const fresh=await request('state?scope=round',null,AbortSignal.timeout(4500))
  if(location.hash!==page||saving||loading||lastReview()||state.round!==roundId||
     fresh.round!==roundId||state.reviewed!==fresh.reviewed)return
  if(page==='#quality'){
   applyRound(fresh)
   resultProgress()
  }else if(identity(state.current)===identity(fresh.current)){
   state.progress=fresh.progress
   state.upcoming=fresh.upcoming
   countVotes()
   prefetch()
  }
 }catch{
  if(location.hash==='#quality')$('nextDetails').textContent='Не удалось обновить прогресс. Повторим через 5 с.'
 }
}
setInterval(updateProgress,5000)
function metrics(){
 resultProgress()
 shadowReport()
 qualityOverview()
 const last=state.last_result
 const summary=last?.summary
 $('resultScope').hidden=!summary
 $('resultScope').replaceChildren(new Option('Последний раунд','last'),new Option('Все раунды','all'))
 $('continueRound').textContent='К сверке · Раунд '+state.round+' →'
 $('filters').replaceChildren()
 let kind=''
 function draw(){
  const latest=summary&&$('resultScope').value==='last'
  const sample=latest&&({active:'Активный выбор',audit:'Мини-сверка',dependent:'Повторная выборка после активного отбора'})[summary.sample]
  $('resultTitle').textContent=latest?'Итоги раунда '+summary.round:'Сравнение моделей'
  $('resultVotes').hidden=!latest
  if(latest){
   $('resultVotes').replaceChildren(...['Постов · '+summary.posts,'Вложений · '+(summary.yes+summary.no+summary.skip),
    'Понравилось · '+summary.yes,'Не понравилось · '+summary.no,'Пропущено · '+summary.skip].map(label=>{
    const span=document.createElement('span');span.textContent=label;return span
   }))
   if(sample){
    const note=document.createElement('small')
    note.textContent=sample+' · раунд не входит в независимые метрики.'
    $('resultVotes').append(note)
   }
  }
  const data=latest?last.metrics:state.metrics
  for(const b of $('filters').children)b.setAttribute('aria-pressed',b.value===kind)
  const scores=Object.entries(data).map(([version,rows])=>{
   const all=rows.filter(x=>!kind||x[2]===kind).sort((a,b)=>b[0]-a[0])
   if(!all.length)return null
   const total=all.filter(x=>x[1]>0).length,k=Math.min(25,Math.ceil(all.length/2)),found=all.slice(0,k).filter(x=>x[1]>0).length
   const picked=all.filter(x=>x[0]*100>=state.threshold),hits=picked.filter(x=>x[1]>0).length
   const pct=(a,b)=>b?Math.round(100*a/b)+'%':'—'
   return '<div class="line"><b>'+safe(version)+'<small>Порог '+state.threshold+' · Полнота '+pct(hits,total)+' · Точность '+pct(hits,picked.length)+'</small></b><span>В топ-'+k+' найдено '+found+' из '+total+' понравившихся</span><span>Вне топа · '+(total-found)+'<small>Размечено вложений · '+all.length+'</small></span></div>'
  })
  $('scores').innerHTML=sample?'Независимые метрики доступны в разделе «Все раунды».':
   scores.join('')||(kind?'Нет оценок для этого типа медиа.':'Для сравнения нужны прогнозы до сверки и завершённый раунд.')
 }
 for(const [k,label] of [['','Все'],['photo','Фото'],['video','Видео'],['animation','GIF']]){
  const b=document.createElement('button')
  b.textContent=label;b.value=k;b.onclick=()=>{kind=k;draw()};$('filters').append(b)
 }
 $('resultScope').onchange=draw
 draw()
}
let shelf=0,listRevision=0
const shelves=[[],['queued','sending','pending'],['approved','publishing','cancelled','uncertain'],['sent']]
const params=()=>({archive:true,limit:+$('batchSize').value})
function invalidate(){
 listRevision++;tag='';$('release').disabled=true;$('count').textContent='';$('preview').replaceChildren()
}
function shelfButton(parent,title,run){
 const b=document.createElement('button');b.textContent=title
 b.onclick=async()=>{b.disabled=true;try{await run()}catch(e){notice(e.message)}finally{b.disabled=false}}
 parent.append(b);return b
}
let paletteSync
const motionCache=new Map()
function swatch(button,icon){
 const title=icon.number?'Особая реакция №'+icon.number+(icon.alt?' · '+icon.alt:''):icon.id
 button.setAttribute('aria-label',title)
 const img=new Image(30,30)
 if(icon.image){
  img.alt='';img.src=thumbnail(icon.image,'image/png')
  button.append(img)
 }else button.append(icon.alt||(icon.number?'':' '+icon.id))
 if(icon.number){
  const number=document.createElement('small')
  number.textContent='№'+icon.number
  button.append(number)
 }
 button.title=title
 if(!icon.animated||!icon.image||matchMedia('(prefers-reduced-motion: reduce)').matches)return
 const poster=img.src
 let active=false
 async function play(){
  active=true
  if(!motionCache.has(icon.id)){
   const load=(remote?remote.fetch('panel/reaction-art/'+icon.id.slice(7)):fetch('/api/reaction-art/'+icon.id.slice(7),{headers:{Authorization:'Bearer '+key}}))
    .then(r=>r.ok?r.blob():null).then(b=>b?URL.createObjectURL(b):null).catch(()=>null)
   motionCache.set(icon.id,load)
  }
  const url=await motionCache.get(icon.id)
  if(active&&url&&button.isConnected)img.src=url
 }
 function stop(){active=false;img.src=poster}
 button.addEventListener('pointerenter',play);button.addEventListener('focus',play)
 button.addEventListener('pointerleave',stop);button.addEventListener('blur',stop)
}
function paletteInfo(p){
 const info=p.palette||{}
 $('reactionPalette').hidden=!info.stamp&&!p.icons.length&&!info.pending&&!info.error
 $('paletteTitle').textContent='Реакции канала · '+p.icons.length+(info.custom?' · Особых '+info.custom:'')
 $('paletteStatus').textContent=info.error?'Обновление отложено. Сохранён последний список.':
  info.pending?'Обновляем…':info.stamp?'Обновлено в '+new Date(info.stamp*1000).toLocaleTimeString('ru',{hour:'2-digit',minute:'2-digit'}):''
 $('paletteSwatches').replaceChildren()
 for(const icon of p.icons){
  const sample=document.createElement('span')
  sample.setAttribute('role','img')
  swatch(sample,icon)
  if(icon.number)sample.tabIndex=0
  $('paletteSwatches').append(sample)
 }
 const hint=p.maximum===1?'Можно выбрать одну реакцию.':
  p.maximum===3?'Можно выбрать до трёх реакций.':'Можно выбрать до двух реакций.'
 $('paletteHint').textContent=info.pending&&!p.icons.length?'Получаем список из Telegram.':!p.icons.length?'В канале нет доступных реакций.':hint+
  (info.custom?' Номера особых эмодзи совпадают с номерами в Resend.':'')+
  (info.fallback?' У части эмодзи временно упрощённое превью.':'')+
  (info.manual?.length?' Пока только вручную — '+p.icons.filter(i=>info.manual.includes(i.id)).map(i=>'№'+i.number).join(', ')+'.':'')
}
async function refreshPalette(signal){
 if(!state.publication)return
 paletteInfo(state.publication)
 try{
  for(let i=0;i<45&&!signal.aborted;i++){
   const data=await (!permitted('delivery')||i?request('state?scope=palette',null,signal):request('refresh-reactions',{},signal))
   if(signal.aborted||location.hash!=='#batch')return
   const p=state.publication
   const changed=data.palette?.version!==p.palette?.version
   Object.assign(p,data);paletteInfo(p)
   if(changed&&$('preview').childElementCount){
    if(shelf)await showShelf(shelf)
    else{
     tag='';$('release').disabled=true
     for(const area of document.querySelectorAll('#preview .iconChoices'))area.remove()
     $('batchHint').textContent='Изменились реакции канала. Рассчитайте состав ещё раз.'
    }
   }
   if(!data.palette?.pending||data.palette.error)return
   await new Promise(resolve=>setTimeout(resolve,2500))
  }
 }catch{
  if(!signal.aborted)$('paletteStatus').textContent='Показан сохранённый список'
 }
}
let feedbackChanged=false,feedbackRequest=0
function editIcons(block,row){
 const p=state.publication
 if(!row.choice||!p)return
 if(!p.icons.length){
  if(row.choice.origin==='unavailable')block.append('Выбранная реакция удалена. Пост выйдет без реакции.')
  return
 }
 let picked=[...row.choice.icons],open=false
 const controls=document.createElement('div');controls.className='iconChoices'
 block.append(controls)
 const available=new Map(p.icons.map(icon=>[icon.id,icon]))
 function render(focus){
  const head=document.createElement('span')
  head.textContent=({empty:'Без подсказки',manual:'Ваш выбор',model:'Прогноз модели',unavailable:'Реакция удалена · без реакции'})[row.choice.origin]||'Реакции'
  controls.replaceChildren(head)
  const ranked=Array.isArray(row.choice.top3)?row.choice.top3:[]
  const recommended=[...new Set(ranked.filter(id=>available.has(id)))].slice(0,3)
  const rest=p.icons.map(icon=>icon.id).filter(id=>!recommended.includes(id))
  let active
  function buttons(parent,ids){
   for(const id of ids){
    const b=shelfButton(parent,'',()=>{
     if(!open)open=true
     else if(picked.includes(id))picked=picked.filter(x=>x!==id)
     else if(p.maximum===1)picked=[id]
     else if(picked.length<p.maximum)picked.push(id)
     else throw Error('Сначала снимите одну из выбранных реакций')
     render(id)
    })
    swatch(b,available.get(id));b.setAttribute('aria-pressed',picked.includes(id))
    if(id===focus)active=b
   }
  }
  if(open){
   if(recommended.length){
    const label=document.createElement('b')
    label.textContent='Рекомендуем';label.className='reactionLabel'
    controls.append(label)
   }
   for(const ids of [recommended,rest]){
    if(!ids.length)continue
    const group=document.createElement('div')
    group.className='reactionGrid'
    group.setAttribute('role','group')
    group.setAttribute('aria-label',ids===recommended?'Рекомендуем':'Реакции канала')
    controls.append(group);buttons(group,ids)
   }
  }else buttons(controls,picked.filter(id=>available.has(id)))
  if(!permitted('delivery')){for(const b of controls.querySelectorAll('button'))b.disabled=true;return}
  const toggle=shelfButton(controls,open?'Скрыть варианты':picked.length?'Заменить':'Выбрать',()=>{
   open=!open;render(open?recommended[0]||rest[0]:null)
  })
  toggle.setAttribute('aria-expanded',open)
  const save=async values=>{
   const rev=listRevision
   const buttons=controls.querySelectorAll('button')
   for(const b of buttons)b.disabled=true
   try{
    const choice=await request('choose-reaction',{ref:row.ref,rev:row.choice.rev,icons:values})
    feedbackChanged=true
    if(location.hash==='#quality')refreshFeedback()
    if(rev!==listRevision)return
    row.choice=choice;picked=[...choice.icons];open=false;render(null);tag='';$('release').disabled=true
   }finally{
    for(const b of buttons)b.disabled=false
   }
   $('batchHint').textContent='Выбор сохранён. Обновите состав перед отправкой.'
  }
  if(picked.length)shelfButton(controls,'Подтвердить',()=>save(picked))
  shelfButton(controls,'Без реакции',()=>save([]))
  if(focus!==undefined)(active||toggle).focus()
 }
 controls.onkeydown=e=>{
  if(e.key==='Escape'&&open&&!controls.querySelector('button:disabled')){
   e.preventDefault();open=false;picked=[...row.choice.icons];render(null)
  }
 }
 render()
}
async function archivePreview(item,cards){
 const holder=document.createElement('div')
 cards.append(holder)
 try{
  const r=remote?await remote.fetch('media/'+item.key,{priority:'low'}):await fetch('/api/media/'+item.key+'?warm=1',{headers:{Authorization:'Bearer '+key},priority:'low'})
  if(!r.ok)throw Error()
  const blob=await r.blob()
  if(!holder.isConnected)return
  const el=document.createElement(blob.type.startsWith('video/')?'video':'img')
  el.src=URL.createObjectURL(blob);urls.push(el.src)
  if(el.tagName==='VIDEO'){el.controls=true;el.muted=true}
  else el.alt='Позиция '+item.pos
  holder.append(el)
 }catch{
  if(holder.isConnected)shelfButton(holder,'Открыть № '+item.pos,()=>{holder.replaceChildren();return media(item,holder)})
 }
}
function paintList(rows){
 let cursor=0
 function next(){
  for(const row of rows.slice(cursor,cursor+10)){
   const block=document.createElement('div');block.className='entry'
   block.textContent=(row.series?row.series+' · ':'')+'Позиции '+row.items.map(i=>i.pos).join(', ')
   if(row.stamp)block.append(' · Оригинал от '+new Date(row.stamp*1000).toLocaleString('ru',{timeZone:'Europe/Moscow',dateStyle:'short',timeStyle:'short'})+' МСК')
   $('preview').append(block)
   const cards=document.createElement('div');cards.className='cards';block.append(cards)
   if(!shelf){
    for(const item of row.items)archivePreview(item,cards)
    editIcons(block,row)
   }else{
    const when=state.publication.plan[row.id]
    cards.textContent=labels[row.state]+' · '+new Date(1000*(when||row.updated)).toLocaleString('ru',{timeZone:'Europe/Moscow'})+' МСК'+(row.reaction?' · Реакция '+row.reaction:'')
    if(row.choice){
     const selected=document.createElement('div');selected.className='iconChoices'
     selected.textContent=row.choice.origin==='unavailable'?'Реакция удалена · без реакции':row.choice.icons.length?'Выбрано':'Без реакции'
     for(const id of row.choice.icons){
      const sample=document.createElement('span');sample.setAttribute('role','img')
      const icon=state.publication.icons.find(i=>i.id===id)
      if(icon)swatch(sample,icon)
      else sample.textContent=id.startsWith('custom:')?'Особая реакция из истории':id
      selected.append(sample)
     }
     block.append(selected)
    }
    if(permitted('delivery')&&['approved','cancelled'].includes(row.state)&&(row.state==='approved'||row.origin==='archive')){
     const cancel=row.state==='approved'
     shelfButton(block,cancel?'Отменить публикацию':'Вернуть в архив',async()=>{
      await request(cancel?'cancel-send':'restore-offer',{id:row.id});await showShelf(shelf)
     })
    }
   }
  }
  cursor+=10
  if(cursor<rows.length){
   const more=shelfButton($('preview'),'Показать ещё',()=>{more.remove();next()})
  }
 }
 next()
}
async function showShelf(index){
 clearMedia();invalidate();shelf=index
 Array.from($('shelves').children).forEach((b,i)=>b.setAttribute('aria-pressed',i===index))
 $('batchCommit').hidden=$('archiveBar').hidden=index!==0
 if(!index)return
 const rev=listRevision
 const p=await request('publication-queue',{})
 if(rev!==listRevision)return
 state.publication=p
 const rows=p.rows.filter(r=>shelves[index].includes(r.state))
 if(index===1)rows.sort((a,b)=>a.stamp-b.stamp)
 if(index===2)rows.sort((a,b)=>(p.plan[a.id]||Infinity)-(p.plan[b.id]||Infinity))
 $('count').textContent=rows.length?'Постов · '+rows.length:'Здесь пока нет постов.'
 paintList(rows)
}
Array.from($('shelves').children).forEach((b,i)=>b.onclick=()=>showShelf(i).catch(e=>notice(e.message)))
$('batchSize').onchange=()=>{invalidate();clearMedia()}
action('previewBtn',async()=>{
 invalidate();clearMedia();const rev=listRevision,b=await request('preview',params())
 if(listRevision!==rev)return
 if(b.palette_version&&b.palette_version!==state.publication.palette?.version){
  const latest=await request('state?scope=palette')
  if(listRevision!==rev)return
  Object.assign(state.publication,latest);paletteInfo(state.publication)
 }
 $('count').textContent='Исходных постов · '+new Set(b.rows.map(r=>r.post)).size+' / Предложений · '+b.rows.length+' / Вложений · '+b.rows.reduce((n,r)=>n+r.items.length,0)+(b.count?' / В архиве · '+b.count:'')
 paintList(b.rows)
 tag=state.can_send&&state.mode!=='closed'&&!state.publication?.config.pause&&b.rows.length?b.tag:''
 $('release').disabled=!tag
 $('batchHint').textContent=tag?'В основной канал попадут только подтверждённые посты.':b.rows.length?'Отправка закрыта. Проверьте настройки потока.':'Нет подходящих работ.'
})
action('release',async()=>{
 if(!tag||!confirm('Отправить отобранные посты в канал проверки?'))return
 const currentTag=tag
 if(remote)invalidate()
 try{
  const b=await request('release',{...params(),tag:currentTag});invalidate();await load('В очереди на проверку · '+b.count)
 }catch(error){
  if(remote)throw Error('Проверьте очередь и повторно рассчитайте состав.')
  throw error
 }
})
const labels={cancelled:'Отменено',queued:'В очереди',sending:'Отправляем на проверку',pending:'Ждёт решения',approved:'Одобрено',publishing:'Публикуем',sent:'Опубликовано',unsupported:'Превышен лимит отправки ботом',uncertain:'Проверить доставку вручную',revoked:'Снято с проверки',rejected:'Отклонено'}
function modelOptions(selected){
 $('model').replaceChildren(new Option('Выберите версию',''),...state.versions.map(v=>new Option(v,v)))
 $('model').value=selected||''
}
function pubConfig(){
 const c={}
 for(const name of Object.keys(state.publication.config)){
  const input=$('pub-'+name)
  if(input.parentElement.hidden&&['stock','daily'].includes(name)){c[name]=state.publication.config[name];continue}
  if(!input.value||!input.checkValidity())throw Error('Проверьте параметры расписания и реакций')
  c[name]=input.type==='checkbox'?input.checked:input.valueAsNumber
 }
 return c
}
const reactionPercent=n=>n==null?'—':n+'%'
const reactionRate=(value,n)=>reactionPercent(value)+(n==null?'':' · решений '+n)
function feedbackMatrix(matrix,label){
 const rows=Object.entries(matrix)
 const targets=[...new Set(rows.flatMap(([,changes])=>Object.keys(changes)))]
 if(!targets.length)return 'Замен пока нет.'
 const list=rows.flatMap(([from,changes])=>Object.entries(changes).map(([to,count])=>
  '<li>'+safe(label(from))+' → '+safe(label(to))+' · '+safe(count)+'</li>')).join('')
 if(targets.length>6)return '<ul>'+list+'</ul>'
 const header=targets.map(to=>'<th scope="col">'+safe(label(to))+'</th>').join('')
 const body=rows.map(([from,changes])=>'<tr><th scope="row">'+safe(label(from))+'</th>'+
  targets.map(to=>'<td>'+safe(changes[to]??'—')+'</td>').join('')+'</tr>').join('')
 return '<table><thead><tr><th>Было → Стало</th>'+header+'</tr></thead><tbody>'+body+
  '</tbody></table><ul class="mobileChanges">'+list+'</ul>'
}
async function refreshFeedback(){
 const revision=++feedbackRequest
 const p=state.publication
 feedbackChanged=false
 try{
  const {publication}=await request('state')
  if(revision!==feedbackRequest||state.publication!==p||feedbackChanged)return
  p.feedback=publication.feedback
  reactionFeedback(p)
 }catch{
  if(revision!==feedbackRequest||state.publication!==p)return
  feedbackChanged=true
  if(location.hash==='#quality')notice('Не удалось обновить статистику реакций. Обновите состояние.')
 }
}
function reactionFeedback(p){
 const selected=$('feedbackWindow').querySelector('[aria-pressed=true]').dataset.window
 const f=p?.feedback?.[selected]
 $('feedback').hidden=!f
 const total=f?f.n+f.legacy+f.unpredicted:0
 $('feedbackTotal').textContent=f?'Решений · '+total+' / С прогнозом · '+f.n+
  ' / Вручную · '+f.manual+' / Подтверждено · '+f.confirmed+
  ' / Пропущено без прогноза · '+f.unpredicted+' / Неизвестен источник · '+f.legacy:''
 const rates=f?[
  ['Первая (top‑1)',f.top1,f.top1_n??f.n],['В тройке (top‑3)',f.top3,f.top3_n],
  ['Полное совпадение',f.exact,f.n],['Не меняли',f.unchanged,f.n],
  ['Верная вторая',f.second,f.second_n],['Особые · точное совпадение',f.custom?.exact,f.custom?.n]
 ]:[]
 $('feedbackRates').innerHTML=rates.map(([name,value,n])=>
  '<div><b>'+safe(name)+'</b><span>'+safe(reactionRate(value,n))+'</span></div>').join('')
 const icons=new Map((p?.icons||[]).map(icon=>[icon.id,icon]))
 function label(id){
  if(!id)return 'Без реакции'
  if(!id.startsWith('custom:'))return id
  const icon=icons.get(id)
  return icon?.number?((icon.alt||'')+' №'+icon.number).trim():'Особая · '+id.slice(7)
 }
 const entries=Object.entries(f?.icons||{})
 $('feedbackIcons').querySelector('div').innerHTML=entries.map(([id,r])=>
  line(label(id),'Предложено · '+r.predicted+' / Выбрано · '+r.selected,'Сохранено · '+r.kept)).join('')||
  'Пока нет сравнений.'
 $('feedbackMatrix').querySelector('div').innerHTML=f?feedbackMatrix(f.matrix||{},label):''
}
for(const button of $('feedbackWindow').children)button.onclick=()=>{
 for(const b of $('feedbackWindow').children)b.setAttribute('aria-pressed',b===button)
 reactionFeedback(state.publication)
}
function reactionProfile(name,r){
 const pc=reactionPercent
 const metrics=r.n?[
  'Полное совпадение · '+pc(r.exact),'Первая · '+pc(r.top1),
  ...(r.top3!==undefined?['В тройке · '+pc(r.top3)]:[]),
  'Вторая · '+pc(r.second),'Полнота · '+pc(r.recall),'Macro F1 · '+pc(r.macro),
  'С прогнозом · '+pc(r.coverage),
  ...(r.custom_n!==undefined?['Особые · '+reactionRate(r.custom_exact,r.custom_n)]:[])
 ].join(' / '):'Мало данных'
 const result=line(name,'Обучение · '+r.train+' / Проверка · '+r.n,metrics)
 const validation=Object.entries(r.validation||{})
 if(!validation.length)return result
 return result+'<details><summary>Сравнение профилей · '+safe(name)+'</summary>'+
  validation.map(([days,v])=>line((days==='0'?'Без затухания':days+' дней')+
   (String(r.decay_days)===days?' · Выбран':''),'Проверка · '+v.n,
   'Полное совпадение · '+pc(v.exact)+' / В тройке · '+pc(v.top3))).join('')+'</details>'
}
let checkInventory
function publication(){
 clearTimeout(checkInventory)
 const p=state.publication
 reactionFeedback(p)
 if(!p)return
 $('mode').onchange=()=>{
  const mode=$('mode').value
  const automatic=mode==='auto'||mode==='hybrid'
  $('versionLine').hidden=$('thresholdLine').hidden=!automatic
  $('shadowSettings').hidden=mode!=='shadow'
  $('activeSettings').hidden=typeof state.active_learning!=='boolean'||!['review','shadow'].includes(mode)
  $('activeLearning').disabled=!permitted('delivery')||!state.progress||waitingForAudit(state.progress)||state.reviewed>0
  $('automationSettings').hidden=!automatic||!state.automation
  $('videoThreshold').disabled=mode==='hybrid'||!permitted('delivery')
  $('autoHint').textContent=mode==='hybrid'?'Фото отбирает модель. Посты с видео и GIF целиком идут на ручную сверку.':
   'Модель отбирает фото и видео по отдельным порогам. В мини-сверке проверяются пропуски.'
 }
 $('mode').onchange()
 $('quota').textContent='За сегодня · '+p.today+' из '+p.limits.daily+' · МСК'
 $('reactionModel').value=p.model
 for(const [name,value] of Object.entries(p.config)){
  const input=$('pub-'+name)
  if(input.type==='checkbox')input.checked=value
  else input.value=value
 }
 $('publishFields').oninput=()=>{
  try{
   const adaptive=$('pub-adaptive').checked
   const active=adaptive&&$('pub-scheduled').checked
   $('pub-daily').parentElement.hidden=active
   $('pub-stock').parentElement.hidden=active
   $('paceDetails').hidden=!active
   const c=pubConfig()
   const daily=active?(p.pace?.daily??15):c.daily
   const step=Math.round(86400/daily)
   if(active){
    $('paceSummary').textContent='Сегодня · '+daily+' постов в сутки · запас в Resend '+Math.max(15,daily)
    const measured=p.pace?.days?'Средний приток за '+p.pace.days+' дн. · '+p.pace.inflow+' в сутки. ':''
    const forecast=p.pace?'Запас на момент расчёта · '+p.pace.backlog+'. Оценка притока · '+p.pace.estimate+' в сутки. ':''
    $('paceInfo').textContent=measured+forecast+'Старт с 15. Пересчёт в 00:00 МСК, изменение до 3 постов в сутки, максимум 20.'
   }
   const gap=Math.floor(step/60)+' мин'+(step%60?' '+step%60+' с':'')
   $('timing').textContent=!c.scheduled?'После подтверждения, в пределах лимита':
    daily===1?'Раз в сутки в 00:00 МСК':'Круглосуточно с 00:00 МСК · шаг '+gap
  }catch(e){$('timing').textContent=e.message}
 }
 $('publishFields').oninput()
 const inv=p.inventory
 if(inv.state==='running'||(inv.state==='done'&&!p.report.version&&p.icons.length)){
  checkInventory=setTimeout(async()=>{
   if(location.hash!=='#quality')return
   try{
    const data=await request('state')
    if(location.hash==='#quality'){
     state.publication=data.publication
     publication()
    }
   }catch{notice('Обновите состояние для проверки импорта.')}
  },8000)
 }
 $('historyInfo').textContent=inv.state==='done'?'Личных примеров · '+inv.matched+' / Пар · '+inv.pairs+' / Значков · '+p.icons.length+' / Пропущено · '+inv.skipped:
 inv.state==='running'?'Проверено постов · '+(inv.checked||0)+' из '+(inv.total||'…')+(inv.retry>Date.now()/1000?' · Пауза Telegram до '+new Date(inv.retry*1000).toLocaleTimeString('ru'):''):
 inv.state?'Сбор остановлен. Проверьте подключение Telegram.':'История ещё не собрана.'
 $('customReport').textContent=p.palette?.custom?
  'Особые эмодзи · '+p.palette.custom+' / Совпадений с выбором · '+
  (p.palette.compared?p.palette.hits+' из '+p.palette.compared:'пока нет сравнений'):''
 $('reactionReport').innerHTML=Object.entries(p.report||{}).filter(([n])=>n!=='version').map(([n,r])=>reactionProfile(n,r)).join('')
}
action('collectReactions',async()=>{
 await request('inventory-reactions',{})
 await load('Начат сбор личных реакций')
})
const strategies={
 'siglip-cuda-v1':'SigLIP','dino-cpu':'DINO','siglip-dino':'Среднее SigLIP и DINO',
 top20:'Топ-20 · 40%',hybrid:'Гибрид · SigLIP и все видео'
}
const shadowDefaults={'siglip-cuda-v1':47,'dino-cpu':41,'siglip-dino':46,top20:46,hybrid:47,video:70}
function shadowLimits(){
 const config=state.selection?.config
 return Object.fromEntries(Object.entries(shadowDefaults).map(([key,value])=>
  [key,(key==='video'?config?.video:config?.cuts?.[key])??value]))
}
function shadowSettings(){
 const mode=$('mode')
 const option=mode.querySelector('[value=shadow]')
 if(!state.selection)option?.remove()
 else if(!option)mode.add(new Option('Теневой · мои лайки','shadow'),mode.querySelector('[value=auto]'))
 mode.value=state.mode==='review'&&state.selection?.config?.shadow?'shadow':state.mode
 const limits=shadowLimits()
 $('shadowCuts').replaceChildren()
 if(!state.selection)return
 for(const [key,value] of Object.entries(limits)){
  const label=document.createElement('label')
  label.textContent=key==='video'?'Видео и GIF · все стратегии':strategies[key]+' · фото'
  const input=document.createElement('input')
  input.type='number';input.min=0;input.max=100;input.required=true;input.name=key;input.value=value
  input.disabled=!permitted('delivery')
  label.append(input);$('shadowCuts').append(label)
 }
}
function setAutomation(policy){
 $('videoThreshold').value=policy.video
 $('miniSize').value=policy.mini
 $('diverseSources').checked=policy.diverse
}
function automationSettings(){
 const config=state.automation,mode=$('mode')
 const option=mode.querySelector('[value=hybrid]')
 if(!config)option?.remove()
 else if(!option)mode.add(new Option('Гибрид · видео вручную','hybrid'))
 if(state.mode==='auto'&&config?.hybrid)mode.value='hybrid'
 $('activeLearning').checked=!!state.active_learning
 $('previousPolicy').hidden=!config?.previous
 $('previousInfo').textContent=config?.previous?'Предыдущая версия · '+config.previous.model:''
 if(config)setAutomation(config)
}
action('restorePolicy',()=>{
 const policy=state.automation?.previous
 if(!policy||!permitted('delivery'))return
 if(!state.versions.includes(policy.model))throw Error('Предыдущая версия недоступна.')
 $('mode').value=policy.hybrid?'hybrid':'auto'
 $('mode').onchange()
 $('model').value=policy.model
 $('autoThreshold').value=policy.threshold
 $('autoThreshold').oninput()
 setAutomation(policy)
 $('previousInfo').textContent='Настройки подставлены. Для применения нажмите «Сохранить настройки».'
})
function stream(){
 const starts=new Set(state.training.map(id=>state.training_dates[id]||state.default_day))
 const first=[...starts][0]
 $('history').textContent=starts.size>1?'Разные даты начала · МСК':first?'С '+first.split('-').reverse().join('.')+' · МСК':'Каналы не выбраны'
 $('total').textContent='Постов в истории · '+state.history+' / Новых · '+state.total+' / Пропущено · '+state.skipped+(state.issues.length?' / Ошибки · '+state.issues.join(', '):'')
 $('worker').textContent=state.worker?'Последняя связь · '+new Date(state.worker*1000).toLocaleString('ru'):'Нет связи'
 shadowSettings();automationSettings();$('only').checked=state.footer_only
 modelOptions(state.model)
 publication();$('autoThreshold').value=state.threshold
 $('autoThreshold').oninput=()=>$('autoValue').textContent=$('autoThreshold').value;$('autoThreshold').oninput()
 $('connection').textContent=!permitted('delivery')?'Управление отправкой доступно в локальной панели':state.can_send?'Бот подключён к очереди':'Отправка отключена на сервере'
 $('offers').innerHTML=state.offers.map(o=>'<div class="line"><b>'+safe(labels[o.state])+'</b><span>'+new Date(o.updated*1000).toLocaleString('ru')+'</span><small>'+safe(o.error||o.id)+'</small></div>').join('')||'Предложения ещё не отправлялись.'
}
action('settings',async()=>{
 const mode=$('mode').value
 const data={publication:pubConfig(),reaction_model:$('reactionModel').value,model:$('model').value,
  mode,threshold:+$('autoThreshold').value,footer_only:$('only').checked}
 if(mode==='shadow'){
  const limits=shadowLimits(),cuts={}
  for(const input of $('shadowCuts').querySelectorAll('input')){
   if(!input.reportValidity())return
   cuts[input.name]=input.valueAsNumber
  }
  if(Object.keys(shadowDefaults).some(key=>cuts[key]!==limits[key]))data.cuts=cuts
 }
 const active=$('activeLearning')
 if(!active.disabled&&!$('activeSettings').hidden&&active.checked!==state.active_learning)data.active_learning=active.checked
 if(state.automation&&['auto','hybrid'].includes(mode)){
  if(!$('videoThreshold').reportValidity()||!$('miniSize').reportValidity())return
  data.automation={video:$('videoThreshold').valueAsNumber,mini:$('miniSize').valueAsNumber,diverse:$('diverseSources').checked}
 }
 if(mode!=='closed'&&!confirm('Разрешить выдачу в канал проверки с выбранными настройками?'))return
 await request('settings',data)
 await load('Настройки сохранены')
})
const fmt=n=>Number(n).toLocaleString('ru')
const bytes=n=>n>=1e9?(n/1e9).toFixed(2)+' ГБ':n>=1e6?(n/1e6).toFixed(1)+' МБ':fmt(Math.ceil(n/1000))+' КБ'
const line=(a,b,c='')=>'<div class="line"><b>'+safe(a)+'</b><span>'+safe(b)+'</span><small>'+safe(c)+'</small></div>'
const share=(n,total)=>total?(100*n/total).toLocaleString('ru',{maximumFractionDigits:1})+'%':'—'
const percent=n=>n==null?'—':n+'%'
function auditReport(audit){
 $('auditReport').hidden=!audit
 if(!audit)return
 const {policy,misses}=audit
 $('auditSummary').textContent='Раунд '+audit.round+' · Проверено пропусков '+audit.checked+
  ' · Постов с видео или GIF вручную '+audit.videos+' · Найдено пропущенных постов '+misses.length
 $('auditPolicy').textContent=(policy.hybrid?'Гибрид':'Автоотбор')+' · '+policy.model+
  ' · Порог фото '+policy.threshold+(policy.hybrid?'':' · Порог видео и GIF '+policy.video)
 $('auditMisses').hidden=!misses.length
 $('auditMisses').querySelector('ul').innerHTML=misses.map(({id,positions})=>
  '<li>'+safe(id)+' · позиции '+safe(positions.join(', '))+'</li>').join('')
}
function qualityOverview(){
 auditReport(state.automation?.audit)
 const quality=state.quality
 $('qualityOverview').hidden=!quality
 if(!quality)return
 const {sources,diversity:d,drift,compute:c}=quality
 const names=new Map(state.catalog?.channels.map(channel=>[channel.id,channel.name]))
 $('sourceDiversity').textContent='Источников · '+d.sources+' / С лайками · '+d.useful_sources+
  ' / Доля крупнейшего · '+percent(d.top_share_pct)+' / Эффективное число · '+(d.effective_sources??'—')
 $('sourceReport').querySelector('div').innerHTML=sources.map(r=>line(names.get(r.source)||r.source,
  'С лайками · '+r.useful+' из '+r.posts+' · '+percent(r.useful_pct)+' / Вклад · '+percent(r.contribution_pct),
  'Одобрено · '+r.approved+' / Отклонено · '+r.rejected+' / Доля одобрений · '+percent(r.approval_pct))).join('')||
  'Пока нет решений по источникам.'
 const windowLabel=w=>w.rounds.length?'Раунды '+w.rounds.join(', ')+' · '+w.hits+' из '+w.likes+' · '+percent(w.recall_pct):'Нет раундов'
 $('driftReport').querySelector('div').innerHTML=drift.map(r=>{
  const delta=r.delta_pp==null?'Недостаточно данных':(r.delta_pp>0?'+':'')+r.delta_pp+' п. п.'
  return line(r.family+' · '+(r.warning?'Снижение · ':'')+delta,
   'Последние · '+windowLabel(r.recent),'Предыдущие · '+windowLabel(r.previous))
 }).join('')||'Пока нет сопоставимых раундов.'
 $('computeStatus').textContent=c.reported_at?(c.fresh?'Свежий отчёт · ':'Отчёт устарел · ')+
  new Date(c.reported_at*1000).toLocaleString('ru'):'Нет отчёта с ПК.'
 const vectors=Object.entries(c.encoders).map(([name,n])=>line(name,'Векторов · '+fmt(n))).join('')
 const models=c.models.map(m=>line(m.version,'Прогнозов · '+m.forecasts+' / Вложений · '+m.items,
  m.compute_ms==null?'Время вычислений неизвестно':fmt(m.compute_ms)+' мс')).join('')
 $('computeReport').querySelector('div').innerHTML=vectors+models
}
function shadowCounts(name,c){
 const liked=c.liked_photo+c.liked_video,found=c.found_photo+c.found_video
 const saved=c.posts-c.shown
 const overview=line(name,'Сохранено · '+found+' из '+liked+' · '+share(found,liked),
  'Открыто · '+c.shown+' из '+c.posts+' / Экономия · '+saved+' · '+share(saved,c.posts))
 const detail=line('Вложения','Видно · '+c.views+' / Предложено · '+c.selected+' / Совпало · '+c.hits,
  'Состав альбомов · '+c.exact_albums+' из '+c.albums+' · '+share(c.exact_albums,c.albums))
 const media=line('Лайки по типам','Фото · '+c.found_photo+' из '+c.liked_photo+' · '+share(c.found_photo,c.liked_photo),
  'Видео и GIF · '+c.found_video+' из '+c.liked_video+' · '+share(c.found_video,c.liked_video))
 const posts=line('Посты с лайками','Открыто · '+c.found_posts+' из '+c.liked_posts,
  'Открыто по правилу видео · '+c.manual+' / Пропущено оценок · '+c.skips)
 return overview+posts+detail+media
}
function shadowStrategy(key,report){
 const {counts:c,misses,extras}=report.strategies[key]
 const name=strategies[key]+' · фото '+report.limits[key]
 const missed=misses.map(({id,positions})=>'Пропущен · '+safe(id)+' · позиции '+safe(positions.join(', ')))
 const lists=[...missed,...extras.map(id=>'Лишний · '+safe(id))]
 const result=shadowCounts(name,c)
 const summary='Пропущено постов · '+misses.length+' / Лишних · '+extras.length
 return result+(lists.length?'<details><summary>'+safe(summary)+'</summary><ul><li>'+
  lists.join('</li><li>')+'</li></ul></details>':'<small>'+safe(summary)+'</small>')
}
function shadowPilot({rounds,totals}){
 $('pilotRounds').textContent=rounds+' из 10 полных сопоставимых раундов'
 $('pilotProgress').value=rounds
 $('pilotResults').innerHTML=rounds?Object.entries(strategies).map(([key,name])=>{
  const c=totals[key]
  const liked=c.liked_photo+c.liked_video,found=c.found_photo+c.found_video
  const saved=c.posts-c.shown
  const status=rounds<10?'Пилот продолжается':!liked?'Нет лайков для оценки':
   found*100>=liked*95&&saved*100>=c.posts*40?'Оба ориентира достигнуты':'Ориентиры не достигнуты'
  return line(name,'Сохранено · '+found+' из '+liked+' · '+share(found,liked),
   'Экономия · '+saved+' из '+c.posts+' · '+share(saved,c.posts)+' / '+status)
 }).join(''):''
}
function shadowReport(){
 const selection=state.selection,report=selection?.latest
 $('shadowReport').hidden=!report&&!selection?.config?.shadow
 $('shadowResults').hidden=!report
 $('shadowSummary').textContent=report?'Раунд '+report.round+' · Сопоставлено постов '+report.paired+' из '+report.total+
  ' · Порог видео и GIF '+report.video+(report.complete?'':' · Вне пилота'):'Сравнение появится после закрытия раунда.'
 if(!report)return
 const keys=Object.keys(strategies)
 updateHTML('shadowStrategies',report.paired?keys.map(key=>shadowStrategy(key,report)).join(''):
  'Нет постов с прогнозами обеих моделей до оценки.')
 $('shadowControl').hidden=!report.active
 $('shadowControl').querySelector('div').innerHTML=report.active&&report.control[keys[0]].posts?
  keys.map(key=>shadowCounts(strategies[key],report.control[key])).join(''):'Нет сопоставимых контрольных постов.'
 shadowPilot(selection)
 const calibration=Object.entries(report.calibration)
 $('shadowCalibration').querySelector('div').innerHTML=calibration.map(([model,types])=>
  Object.entries(types).map(([type,r])=>line((strategies[model]||model)+' · '+(type==='photo'?'Фото':'Видео и GIF'),
   'Оценок · '+r.seen+' / Лайков · '+r.likes,r.cut==null?'Недостаточно данных':
   'Порог · '+r.cut+' / Предложено · '+r.selected+' / Пропущено лайков · '+r.missed)).join('')).join('')||
  'Пока нет данных для калибровки.'
}
const flowFields={round_posts:'Постов в раунде сверки',video_seconds:'Видео в сверке, сек.',preview_seconds:'Превью GIF, сек.',target:'Ориентир, постов',maximum:'Максимум постов',batch:'Батч, ГБ',file:'Файл, ГБ',vps:'Буфер VPS, ГБ',pc:'Буфер ПК, ГБ',uploads:'Передач на ПК',attempts:'Попыток',fit_every:'Обучение каждые N оценок',compare_every:'Сравнение каждые N оценок',calibrate_every:'Калибровка каждые N оценок',audit_border:'Сверка около порога, %',audit_low:'Сверка ниже порога, %'}
const scale=k=>['batch','file','vps','pc'].includes(k)?1e9:1
function updateHTML(id,value){if($(id)._render!==value){$(id).innerHTML=value;$(id)._render=value}}
const pluralFiles=n=>({one:'вложение',few:'вложения',many:'вложений'}[new Intl.PluralRules('ru').select(n)]||'вложений')
const waitReasons={
 ram:'Не хватает оперативной памяти',vram:'Не хватает видеопамяти',
 cpu:'Нет свободных потоков CPU',gpu:'Занят GPU',busy:'Маршрут занят',capacity:'Достигнут лимит ресурсов',
 telemetry:'Нет данных о нагрузке',priority:'В очереди есть более приоритетные задачи',
 disabled:'Маршрут отключён',paused:'Вычисления приостановлены',game:'Игровой режим',
 permission:'Нужен допуск',offline:'ML Hub недоступен'
}
function elapsed(seconds){
 const m=Math.max(0,Math.floor(seconds/60))
 return m>=60?Math.floor(m/60)+' ч '+m%60+' мин':m?m+' мин':'меньше минуты'
}
function renderWait(f,remaining){
 const hub=f.pc?.hub||{},pending=hub.pending||[]
 const live=f.online&&f.mode==='running'
 const waits=live&&!hub.reason?Object.entries(f.pc?.waits||{}).filter(([,w])=>f.delayed||w.retry>f.as_of):[]
 const stamp=f.as_of||Date.now()/1000
 const delay=f.delayed||0
 const status=!live?'':hub.reason||(waits.length?
   [...new Set(waits.map(([,w])=>waitReasons[w.reason]||'Ожидание ML Hub'))].join(' · '):
   pending.length?'Проверьте допуски в ML Hub':delay?'Ожидание повторной попытки':'')
 const message=status+(live&&delay?' · отложено '+fmt(delay)+' '+pluralFiles(delay):'')
 if($('waitStatus').textContent!==message)$('waitStatus').textContent=message
 const ago=f.last_completed?'Последнее завершение · '+elapsed(stamp-f.last_completed)+' назад':
   remaining?'Ещё нет готовых вложений':''
 $('lastDone').textContent=ago
 const box=$('waitInfo')
 box.hidden=!live||!(pending.length||waits.length||delay)
 if(box.hidden)return
 const gib=n=>Number.isFinite(n)?(n/1024).toLocaleString('ru',{maximumFractionDigits:2})+' ГиБ':'нет данных'
 const memory=(label,free,reserve)=>line(label,'Свободно '+gib(free),'Резерв '+gib(reserve))
 let detail=pending.length?line('Доступно маршрутов '+hub.managed+' из '+hub.total,pending.join(', '),'Проверьте разрешения и паузы в ML Hub'):''
 for(const [name,w] of waits){
   const retry=Math.max(0,Math.ceil(w.retry-stamp))
   const request=w.reason==='vram'?' · по манифесту '+gib(w.vram):w.reason==='ram'?' · по манифесту '+gib(w.ram):''
   detail+=line(name,(waitReasons[w.reason]||'Ожидание ML Hub')+request,
     'Ждёт '+elapsed(stamp-w.since)+(retry?' · повтор не раньше чем через '+retry+' с':' · в очереди на повтор'))
 }
 const reasons=waits.map(([,w])=>w.reason)
 if(reasons.includes('ram'))detail+=memory('RAM компьютера',hub.ram_free,hub.reserve)
 if(reasons.includes('vram'))detail+=memory('Видеопамять',hub.vram_free,hub.vram_reserve)
 if(reasons.some(k=>k==='ram'||k==='vram'))detail+='<p class="dim">ML Hub учитывает резерв и заявки других задач. Для модели доступна только часть свободной памяти.</p>'
 if(delay)detail+='<p class="dim">Уже рассчитанные признаки сохранены. Остальные вложения могут обрабатываться вне очереди. Повтор автоматический.</p>'
 updateHTML('waitRows',detail)
}
function renderFlow(f){
 const {pc,online,limits:l,rows}=f
 const count=(key,test=()=>true)=>rows.filter(test).reduce((a,x)=>a+x[key],0)
 const n=count('n'),stages=(...list)=>count('n',r=>list.includes(r.stage))
 const done=stages('completed'),waiting=stages('waiting')
 const channels=new Map(state.catalog.channels.map(x=>[x.id,x.name]))
 const paused=f.mode==='paused',busy=f.mode==='running'
 const runState=paused?'Сбор приостановлен':busy?'Сбор включён':'Инвентаризация'
 if($('runState').textContent!==runState)$('runState').textContent=runState
 $('runReason').textContent=f.warning?'Буфер VPS заполнен на 80% или больше':!online?'ПК не подключён. Вычисления ждут подключения.':pc?.phase||'ПК подключён'
 if(online&&pc?.hub?.reason)$('runReason').textContent=pc.hub.reason
 $('scan').disabled=!permitted('collection')||f.mode==='inventory'||busy
 $('runFlow').disabled=!permitted('collection')||busy
 $('runFlow').textContent=n?'Продолжить сбор':'Начать сбор'
 $('pauseFlow').disabled=!(permitted('collection')||permitted('basic'))||paused
 if(f.limited>Date.now()/1000)$('runReason').textContent='Telegram запросил паузу до '+new Date(f.limited*1000).toLocaleTimeString('ru')
 else if(busy&&!f.room)$('runReason').textContent='Ждём свободного места в буфере VPS'
 renderWait(f,stages('waiting','downloaded','verified','extracted','retry'))
 $('trainNow').disabled=!permitted('collection')||!busy||!online||!done
 $('flowProgress').max=Math.max(1,n);$('flowProgress').value=done
 $('flowInfo').textContent=n?fmt(f.inventory)+' постов · '+fmt(n)+' вложений · '+bytes(count('bytes'))+' по данным Telegram. '+(f.snapshot?'История просмотрена.':'Инвентаризация может быть неполной.'):'Инвентаризация считает публикации и размер вложений без загрузки оригиналов.'
 const batch=f.batch,reads=f.reads,errors=Object.keys(reads?.errors||{}).length
 const readStatus=reads?.channels?line('Прочитано в Telegram',fmt(reads.covered)+' из '+fmt(reads.collected)+' постов',
  'Каналы · '+fmt(reads.confirmed)+' из '+fmt(reads.channels)+(errors?' · Повторим для '+fmt(errors):'')):''
 updateHTML('steps',line('Готово',fmt(done)+' из '+fmt(n),f.active?'Вложение '+f.active.slot+' из '+f.active.total:'')+
 line('В очереди',fmt(waiting),'На VPS · '+fmt(stages('downloaded')))+
 line('Проверено на ПК',fmt(stages('verified','extracted','completed')),'Признаки готовы · '+fmt(stages('extracted','completed')))+
 line('Скорость последней загрузки',f.server_speed?bytes(f.server_speed)+'/с':'Пока нет',pc?.speed?'На ПК · '+bytes(pc.speed)+'/с':'')+
 readStatus+line('Последний батч',batch?batch.posts+' постов · '+batch.files+' файлов':'Пока нет',batch?bytes(batch.size):''))
 const disk=(name,used,cap,free,reserve)=>'<div class="line"><b>'+name+'</b><span>'+bytes(used)+' из '+bytes(cap)+'<meter aria-label="'+name+'" max="'+cap+'" value="'+used+'" high="'+cap*.8+'" optimum="0"></meter></span><small>Свободно '+bytes(free)+' · резерв '+bytes(reserve)+'</small></div>'
 updateHTML('disks',disk('VPS',f.used,l.vps,f.free,l.server_reserve)+(pc&&online?disk('ПК',pc.used,l.pc,pc.free,l.pc_reserve):line('ПК','Нет свежих данных','Лимит '+bytes(l.pc))))
 $('problemsTitle').textContent='Проблемные вложения · '+stages('failed','retry','oversize')
 $('retryAll').hidden=!f.issues.some(x=>x.stage!=='oversize')
 const problem=r=>String(r.issue||'').replace(/^fetch:/,'Загрузка из Telegram · ')
 updateHTML('problems',(f.overdue?line('Более 72 часов',f.overdue,'Нужно ваше решение'):'')+
 f.issues.map(r=>'<div class="line"><b>'+safe(r.post)+' · № '+r.slot+'</b><span>'+safe(problem(r))+' · '+bytes(r.size)+'</span>'+(r.stage==='oversize'?'<small>Отложено</small>':'<button data-retry="'+r.id+'">Повторить · '+r.tries+' из '+l.attempts+'</button>')+'</div>').join('')+
 (f.issues.length?'':'<p class="dim">Ошибок нет</p>'))
 if(!$('fields').children.length)$('fields').innerHTML=Object.entries(flowFields).map(([k,title])=>'<label>'+title+'<input name="'+k+'" type="number" required min="'+(scale(k)>1?0.01:1)+'" step="'+(scale(k)>1?0.01:1)+'" max="'+f.maxima[k]/scale(k)+'" value="'+l[k]/scale(k)+'"></label>').join('')
 updateHTML('composition',[1,0].map(h=>line(h?'Обучение':'Новые посты',fmt(count('n',r=>r.history===h))+' вложений',bytes(count('bytes',r=>r.history===h)))).join('')+
 line('Уникальных файлов',fmt(f.unique),'Оценок · '+fmt(f.labels))+
 line('Фото · Видео · GIF',['photo','video','animation'].map(k=>fmt(count('n',r=>r.kind===k))).join(' · ')))
 updateHTML('byChannel',f.sources.map(r=>line(channels.get(r.source)||r.source,(r.history?'Обучение':'Новые посты')+' · '+r.posts+' постов',r.files+' вложений · '+bytes(r.bytes))).join('')||'<p class="dim">Сначала запустите инвентаризацию.</p>')
 updateHTML('coverage',pc?line('ML Hub',!online?'ПК не подключён':pc.hub?.reason||(pc.hub?.total?'Доступно маршрутов '+pc.hub.managed+' из '+pc.hub.total:'Нет данных о допусках'),pc.recipes.length+' конфигураций')+Object.entries(pc.models).map(([k,v])=>line(k,fmt(v)+' векторов','Сохранены на ПК')).join(''):'Нет данных от ПК')
 updateHTML('fitInfo',pc?pc.versions.map(v=>line(v.version,v.history+' постов',v.labels+' оценок')).join(''):'')
 const report=f.measurement||{}
 updateHTML('recommend',Object.entries(report.summary||{}).map(([name,r])=>line(name,'Совпало '+r.hits+' из '+r.positive+' положительных оценок',report.thresholds?.[name]!==undefined?'Рекомендуемый порог F2 · '+report.thresholds[name]:'Отобрано · '+r.selected)).join('')||'<p class="dim">Сравнение после '+l.compare_every+' решений, рекомендация порога после '+l.calibrate_every+'. Учитываются слепые оценки из завершённых раундов.</p>')
 $('checkpoint').textContent=pc?.backup?'Копия базы на ПК · '+new Date(pc.backup*1000).toLocaleString('ru'):'Локальной копии пока нет'
}
let flowId=0,lastFlow=null
async function readFlow(data){
 const ticket=++flowId
 const f=await request('pipeline',data)
 if(ticket===flowId){
  if(remote)state.collection_paused=f.mode==='paused'
  renderFlow(lastFlow=f)
 }
}
function refreshFlow(){
 if(state&&!document.hidden&&(!remote||remote.visible())&&['#dataset','#collection'].includes(location.hash))readFlow().catch(e=>notice(e.message))
}
setInterval(refreshFlow,5000)
action('scan',()=>readFlow({op:'inventory'}))
action('runFlow',async()=>{if(confirm('Начать сбор и обработку через ML Hub? В источниках новых постов Telegram отметит прочитанными все сообщения до последнего скачанного поста включительно.'))await readFlow({op:'running'})})
action('pauseFlow',()=>readFlow({op:'paused'}))
action('retryAll',()=>readFlow({op:'retry',id:0}))
action('trainNow',async()=>{await readFlow({op:'retrain'});$('status').textContent='Запрос передан в очередь ПК'})
$('problems').onclick=e=>{if(e.target.dataset.retry)readFlow({op:'retry',id:+e.target.dataset.retry}).catch(e=>notice(e.message))}
$('limitForm').onsubmit=async e=>{
 e.preventDefault()
 const values=Object.fromEntries([...new FormData(e.target)].map(([k,v])=>[k,Math.round(Number(v)*scale(k))]))
 if(loading||saving||lastReview()){notice('Дождитесь сохранения и повторите.');return}
 if(values.round_posts<=state.reviewed&&draft&&!draft.sent&&!draft.conflict&&
    (draft.votes.some(v=>v!==null)||draft.groups.some((g,i)=>g!==state.current?.groups[i]))){
  notice('Этот лимит завершит раунд. Сначала сохраните оценки текущего поста в «Сверке».')
  return
 }
 loading++
 $('grid').inert=true
 try{
  await readFlow({op:'limits',values})
  if(values.round_posts!==state.round_limit){
   const fresh=await request('state')
   if(fresh.round!==state.round){
    $('limitsBox').open=false
    showResults(fresh,'#collection')
    return
   }
   for(const k of ['round_limit','round','panel','current','reviewed','total','waiting','progress','upcoming'])state[k]=fresh[k]
   if(!$('round').hidden){clearMedia();round()}
  }
  $('limitsBox').open=false;notice('');$('status').textContent='Лимиты сохранены'
 }catch(err){notice(err.message)}
 finally{loading--;$('grid').inert=false;voteControls()}
}
function view(){
 stopWaiting()
 trimWarm()
 if(lastReview()&&location.hash!=='#round')commitPrevious()
 if(!state||remote&&!remote.visible())return
 const id=location.hash.slice(1)
 if((id==='training')!==training){
  if(!$('undo').disabled&&!confirm('Перейти без сохранения выбора?')){history.replaceState(null,'',training?'#training':'#sources');return}
  initSources()
 }
 const name=['sources','round','quality','batch','review','stream','collection','dataset'].includes(id)?id:'sources'
 document.querySelectorAll('section').forEach(s=>s.hidden=s.id!==name)
 const entering=name==='sources'&&state.account
 if(permitted('telegram')&&entering&&!inSources)reloadCatalog()
 if(!entering&&catalogSync){
  catalogSync.abort();catalogSync=null;$('refresh').disabled=false
 }
 inSources=entering
 document.querySelectorAll('nav a').forEach(a=>{if(a.hash==='#'+(['collection','dataset'].includes(name)?'stream':name))a.setAttribute('aria-current','page');else a.removeAttribute('aria-current')})
 document.querySelectorAll('.flowTabs a').forEach(a=>a.hash==='#'+name?a.setAttribute('aria-current','page'):a.removeAttribute('aria-current'))
 refreshFlow()
 if(name==='quality'){
  resultProgress();publication()
  if(feedbackChanged)refreshFeedback()
 }
 if(name==='stream')$('mode').onchange()
 clearMedia();invalidate()
 paletteSync?.abort()
 for(const image of motionCache.values())image.then(url=>{if(url)URL.revokeObjectURL(url)})
 motionCache.clear()
 if(name==='batch'){
  showShelf(0);paletteSync=new AbortController();refreshPalette(paletteSync.signal)
 }
 if(name==='round')round();notice('');$('status').textContent='';scrollTo(0,0)
 if(name==='round')positionReview()
}
function positionReview(){
 if(state.current&&$('grid').getBoundingClientRect().bottom>innerHeight){
  const top=$('roundCount').parentElement
  const box=$('grid').getBoundingClientRect().bottom-top.getBoundingClientRect().top
  if(box+16<=innerHeight)top.scrollIntoView({block:'start'})
  else $('grid').scrollIntoView({block:'start'})
 }
}
async function load(msg=''){
 if(saving||loading||lastReview()||remote&&!remote.visible())return
 stopWaiting()
 cancelVote()
 loading++
 voteControls()
 try{state=await request('state')}finally{loading--;voteControls();scheduleWait()}
 if(remote&&!remote.visible())return
 if(remote)configurePermissions()
 if(!remote){sessionStorage.setItem('owner',key);$('key').value='';$('login').hidden=true}
 $('shell').hidden=false
 initSources();stream();metrics();view();$('status').textContent=msg
}
if(!remote)$('login').onsubmit=e=>{e.preventDefault();key=$('key').value.trim();load().catch(e=>notice(e.message))}
$('logout').onclick=async()=>{
 if(remote)return remote.logout()
 if(lastReview()||saving){notice('Дождитесь сохранения ответов.');return}
 clearMedia();trimWarm()
 try{await request('revoke-playback',{},AbortSignal.timeout(3000))}catch{}
 sessionStorage.removeItem('owner');location.reload()
}
action('reload',()=>load('Состояние обновлено'))
window.onhashchange=view
function configurePermissions(){
 const groups={collection:['apply','scan','runFlow','pauseFlow','retryAll','trainNow'],
  delivery:['settings','collectReactions','release','restorePolicy']}
 for(const [capability,ids] of Object.entries(groups)){
  for(const id of ids){
   const button=$(id)
   button.disabled=!permitted(capability)
   button.title=button.disabled?'Доступно в локальной панели':''
  }
 }
 $('limitForm').inert=$('problems').inert=!permitted('collection')
 if(permitted('basic')&&!permitted('collection')){
  $('pauseFlow').disabled=false
  $('pauseFlow').title=''
  $('apply').title='Добавление каналов при остановленном сборе'
  $('sourceStart').querySelector('[value=unread]').disabled=true
 }
 $('publishFields').inert=!permitted('delivery')
 $('shadowCuts').inert=!permitted('delivery')
 $('automationSettings').inert=!permitted('delivery')
 $('mode').disabled=$('model').disabled=$('autoThreshold').disabled=!permitted('delivery')
}
if(remote){
 document.addEventListener('panel-open',()=>load().catch(remote.failure))
 document.addEventListener('panel-hide',event=>{
  endAuth()
  for(const pending of reviewQueue)clearTimeout(pending.timer)
  if(lastReview())event.detail.reviews=reviewQueue.map(item=>item.payload)
  if(saving)queueMicrotask(()=>remote.failure(Error('401')))
  reviewQueue.length=0
  savedDrafts.clear()
  stopWaiting();trimWarm();clearMedia()
  for(const url of inlineImages.values())URL.revokeObjectURL(url)
  inlineImages.clear()
  catalogSync?.abort();paletteSync?.abort()
 })
}else if(key)load().catch(e=>notice(e.message))
