'use strict'
const $=id=>document.getElementById(id)
const safe=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
let state,selected,committed,folder=0,folderNames=[],catalog=[],tag='',roundVotes=[],urls=[],generation=0
let key=sessionStorage.getItem('owner')||''
if(/^#login=[A-Za-z0-9_-]{32,120}$/.test(location.hash)){
 key=location.hash.slice(7);history.replaceState(null,'',location.pathname)
}
function notice(s){$('alert').hidden=!s;$('alert').textContent=s}
async function request(path,data){
 const r=await fetch('/api/'+path,{method:data?'POST':'GET',headers:{Authorization:'Bearer '+key,'Content-Type':'application/json'},body:data?JSON.stringify(data):undefined})
 if(!r.ok)throw Error(r.status===401?'Проверьте ключ доступа':r.status===409?await r.text():'Запрос не выполнен. Повторите попытку.')
 return r.json()
}
function action(id,fn){$(id).onclick=async()=>{let b=$(id);if(b.disabled)return;b.disabled=true;notice('');try{await fn()}catch(e){notice(e.message)}finally{b.disabled=false;if(id==='apply')showSources();if(id==='release')b.disabled=!tag}}}
const inFolder=(n,i)=>n===0|| (n===folderNames.length?selected.has(i):n===folderNames.length-1?!catalog[i][2].length:catalog[i][2].includes(n))
const members=n=>catalog.map((r,i)=>i).filter(i=>inFolder(n,i))
function buildFolders(){ $("folders").innerHTML=folderNames.map((name,n)=>`<div class="folder">${n?'<label><input type="checkbox" aria-label="Все каналы папки «'+safe(name)+'»" data-check="'+n+'"></label>':''}<button data-folder="${n}">${safe(name)}<span></span></button></div>`).join('') }
function showSources(moveFocus){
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
const [name,user]=catalog[i],initials=name.split(' ').slice(0,2).map(x=>x[0]).join('').toUpperCase()
return `<button data-peer="${i}" class="tile" aria-pressed="${selected.has(i)}"><span class="av" aria-hidden="true">${safe(initials)}</span><strong>${safe(name)}</strong><small>${user?'@'+safe(user):'Частный канал'}</small><span class="tick" aria-hidden="true">✓</span></button>`
}).join('')||'<div class="nofound"><p style="margin:auto">'+(q?'Совпадений нет':'Нет доступных каналов')+'</p><button class="plain" id="allSources">Показать все каналы</button></div>'
const dirty=selected.size!==committed.size||[...selected].some(i=>!committed.has(i))
$('selectedCount').textContent='Выбрано каналов · '+selected.size
$('msg').textContent=dirty?(selected.size?'Есть несохранённые изменения':'Сохранение остановит сбор со всех внешних каналов'):'Изменений нет'
$('undo').disabled=$('apply').disabled=!dirty
$('sourceState').textContent=committed.size?'Подключено · '+committed.size:'Каналы не выбраны'

if(moveFocus!==undefined){let next=$('catalog').querySelector('[data-peer="'+moveFocus+'"]')||$('catalog').querySelector('button');next?.focus({preventScroll:true})}
}
function pickFolder(n){folder=n;$('query').value='';showSources()}
$('query').oninput=()=>showSources()
$('chosen').onclick=()=>pickFolder(folder===folderNames.length?0:folderNames.length)
$('folders').onclick=e=>{let b=e.target.closest('button');if(b){pickFolder(+b.dataset.folder);b.parentNode.scrollIntoView({block:'nearest',inline:'nearest'})}}
$('folders').onchange=e=>{let t=e.target;members(+t.dataset.check).forEach(i=>t.checked?selected.add(i):selected.delete(i));$('note').textContent='';showSources()}
$('catalog').onclick=e=>{let b=e.target.closest('button');if(!b)return;if(b.id==='allSources'){pickFolder(0);$('query').focus();return}let i=+b.dataset.peer;selected.has(i)?selected.delete(i):selected.add(i);$('note').textContent='';showSources(i)}

$('undo').onclick=()=>{selected=new Set(committed);pickFolder(0);$('query').focus()}
action('apply',async()=>{
 let next=new Set(selected)
 if([...committed].some(i=>!next.has(i))&&!confirm('Исключить источники? Выдача остановится, прогнозы будут пересчитаны, ожидающие предложения будут отозваны.'))return
 await request('sources',{ids:[...next].map(i=>catalog[i][3]),rev:state.rev})
 await load('Список сохранён');$('note').textContent='Список сохранён';showSources()
})
action('refresh',async()=>{
 if(!$('apply').disabled&&!confirm('Обновление отменит несохранённый выбор. Продолжить?'))return
 await request('refresh',{});await load('Запрошено обновление каталога. Повторите проверку через несколько секунд.')
})
function initSources(){
 folderNames=['Все',...state.catalog.folders.map(f=>f.title),'Без папки']
 const folders=state.catalog.folders.map(f=>f.id)
 catalog=state.catalog.channels.map(c=>[c.name||'Без названия',c.user,c.folders.map(id=>folders.indexOf(id)+1).filter(Boolean),c.id])
 for(const id of state.sources)if(!catalog.some(c=>c[3]===id))catalog.push(['Недоступен · '+id,'',[],id])
 committed=new Set(members(0).filter(i=>state.sources.includes(catalog[i][3])));selected=new Set(committed)
 buildFolders();pickFolder(0)
 $('reader').textContent=!state.account?'Сессия Telegram не подключена. Подключите её на сервере.':state.reader==='online'?'Список получен из Telegram':'Ожидаем Telegram · '+state.reader
}
function clearMedia(){generation++;urls.forEach(x=>URL.revokeObjectURL(x));urls=[]}
async function media(item,container,zoom=false){
 const gen=generation
 const video=item.kind==='video'||item.mime==='video/mp4'
 const element=document.createElement(video?'video':'img')
 element.alt='Вложение '+item.pos
 if(video){element.controls=true;element.playsInline=true;element.preload='metadata'}
 const label=document.createElement('small');label.textContent='Загрузка…';container.append(label)
 try{
 const r=await fetch('/api/media/'+item.key,{headers:{Authorization:'Bearer '+key}})
 if(!r.ok)throw Error()
 const data=await r.blob()
 if(gen!==generation||!container.isConnected)return
 const url=URL.createObjectURL(data.slice(0,data.size,video?'video/mp4':item.kind==='animation'?'image/gif':'image/jpeg'))
 urls.push(url);element.src=url
 element.onerror=()=>{label.textContent='Не удалось открыть файл';element.replaceWith(label)}
 if(zoom&&!video){const b=document.createElement('button');b.className='expand';b.append(element);b.onclick=()=>{$('large').replaceChildren(element.cloneNode());$('zoom').showModal()};label.replaceWith(b)}
 else label.replaceWith(element)
 }catch{label.textContent='Ошибка загрузки. Обновите страницу.'}
}
$('close').onclick=()=>$('zoom').close()
function round(){
 const p=state.current
 $('roundInfo').textContent='Раунд '+state.round+' · Проверено постов '+state.reviewed+(state.panel.length?' · Моделей в раунде '+state.panel.length:'')
 $('grid').replaceChildren();$('save').hidden=!p;$('closeRound').disabled=!state.reviewed
 if(!p){$('grid').textContent=state.total&&!state.panel.length?'Ждём прогнозы всех моделей для этого раунда.':'Нет новых работ для сверки.';return}
 roundVotes=p.items.map(()=>null)
 p.items.forEach((item,i)=>{
 let tile=document.createElement('div');tile.innerHTML='<div class="view"></div><div class="votes"></div><label>№'+item.pos+' · Съёмка<select>'+['?','-',...'ABCDEFGHIJ'].map(x=>'<option value="'+x+'">'+(x==='?'?'Неясно':x==='-'?'Отдельно':'Серия '+x)+'</option>').join('')+'</select></label>'
 tile.querySelector('select').value=p.groups[i]
 for(const [v,label] of [[1,'Да'],[-1,'Нет'],[0,'Пропустить']]){
 const b=document.createElement('button');b.textContent=label;b.setAttribute('aria-label',label+', вложение '+item.pos);b.setAttribute('aria-pressed','false')
 b.onclick=()=>{roundVotes[i]=v;tile.querySelectorAll('.votes button').forEach(t=>t.setAttribute('aria-pressed',t===b))}
 tile.querySelector('.votes').append(b)
 }
 $('grid').append(tile);media(item,tile.querySelector('.view'),true)
 })
}
action('save',async()=>{
 if(roundVotes.includes(null))throw Error('Отметьте каждую работу или выберите «Пропустить».')
 await request('review',{id:state.current.id,revision:state.current.revision,round:state.round,votes:roundVotes,groups:[...$('grid').querySelectorAll('select')].map(s=>s.value)})
 await load('Сверка сохранена. Публикаций нет.')
})
action('closeRound',async()=>{if(confirm('Завершить раунд по сохранённым оценкам?')){await request('close',{round:state.round});await load('Раунд завершён')}})
function metrics(kind=''){
 $('filters').replaceChildren()
 for(const [k,label] of [['','Все'],['photo','Фото'],['video','Видео'],['animation','GIF']]){
  let b=document.createElement('button');b.textContent=label;b.setAttribute('aria-pressed',kind===k);b.onclick=()=>metrics(k);$('filters').append(b)
 }
 const scores=Object.entries(state.metrics).map(([version,rows])=>{
 const all=rows.filter(x=>!kind||x[2]===kind).sort((a,b)=>b[0]-a[0])
 const total=all.filter(x=>x[1]>0).length,k=Math.min(25,Math.ceil(all.length/2)),found=all.slice(0,k).filter(x=>x[1]>0).length
 const picked=all.filter(x=>x[0]*100>=state.threshold),hits=picked.filter(x=>x[1]>0).length
 const pct=(a,b)=>b?Math.round(100*a/b)+'%':'—'
 return '<div class="line"><b>'+safe(version)+'<small>Порог '+state.threshold+' · Полнота '+pct(hits,total)+' · Точность '+pct(hits,picked.length)+'</small>'+'</b><span>В топ-'+k+' найдено '+found+' из '+total+' понравившихся</span><span>Пропущено · '+(total-found)+'<small>Размечено вложений · '+all.length+'</small></span></div>'
 });$('scores').innerHTML=scores.join('')||'Для сравнения нужны прогнозы до сверки и завершённый раунд.'
}
function invalidate(){tag='';$('release').disabled=true;$('count').textContent='';$('preview').replaceChildren();$('thr').textContent=$('threshold').value}
$('threshold').oninput=$('recheck').onchange=invalidate
const params=()=>({threshold:+$('threshold').value,recheck:$('recheck').checked})
action('previewBtn',async()=>{
 invalidate();clearMedia();let opts=params();const b=await request('preview',opts)
 if(JSON.stringify(opts)!==JSON.stringify(params()))return
 $('count').textContent='Постов · '+b.rows.length+' / Вложений · '+b.rows.reduce((n,r)=>n+r.items.length,0)
 for(const row of b.rows){
 let block=document.createElement('div');block.className='entry';block.textContent='Позиции '+row.items.map(i=>i.pos).join(', ')
 let cards=document.createElement('div');cards.className='cards';block.append(cards);$('preview').append(block)
 for(const item of row.items)media(item,cards)
 }
 tag=state.can_send&&state.mode!=='closed'&&b.rows.length?b.tag:''
 $('release').disabled=!tag
 if(!tag)$('status').textContent=b.rows.length?'Отправка закрыта. Проверьте настройки потока.':'Нет подходящих работ.'
})
action('release',async()=>{
 if(!tag||!confirm('Отправить отобранные посты в канал проверки?'))return
 const b=await request('release',{...params(),tag});invalidate();await load('В очереди на проверку · '+b.count)
})
const labels={queued:'В очереди',sending:'Отправляем на проверку',pending:'Ждёт решения',approved:'Одобрено',publishing:'Публикуем',sent:'Опубликовано',uncertain:'Проверить доставку вручную',revoked:'Снято с проверки',rejected:'Отклонено'}
function stream(){
 $('history').textContent=state.history_since?'С '+new Date(state.history_since*1000).toLocaleDateString('ru',{timeZone:'Europe/Moscow'}):'Дата не настроена'
 $('total').textContent='Постов в истории · '+state.history+' / Новых · '+state.total+' / Пропущено · '+state.skipped+(state.issues.length?' / Ошибки · '+state.issues.join(', '):'')
 $('worker').textContent=state.worker?'Последняя связь · '+new Date(state.worker*1000).toLocaleString('ru'):'Нет связи'
 $('mode').value=state.mode;$('only').checked=state.footer_only
 $('model').replaceChildren(new Option('Выберите версию',''),...state.versions.map(v=>new Option(v,v)))
 $('model').value=state.model||'';$('threshold').value=$('autoThreshold').value=state.threshold
 $('autoThreshold').oninput=()=>$('autoValue').textContent=$('autoThreshold').value;$('autoThreshold').oninput()
 $('connection').textContent=state.can_send?'Бот подключён к очереди':'Отправка отключена на сервере'
 $('offers').innerHTML=state.offers.map(o=>'<div class="line"><b>'+safe(labels[o.state])+'</b><span>'+new Date(o.updated*1000).toLocaleString('ru')+'</span><small>'+safe(o.error||o.id)+'</small></div>').join('')||'Предложения ещё не отправлялись.'
}
action('settings',async()=>{
 if($('mode').value!=='closed'&&!confirm('Разрешить выдачу в канал проверки с выбранными настройками?'))return
 await request('settings',{model:$('model').value,mode:$('mode').value,threshold:+$('autoThreshold').value,footer_only:$('only').checked})
 await load('Настройки сохранены')
})
function view(){
 if(!state)return
 const id=location.hash.slice(1),name=['sources','round','quality','batch','review','stream'].includes(id)?id:'sources'
 document.querySelectorAll('section').forEach(s=>s.hidden=s.id!==name)
 document.querySelectorAll('nav a').forEach(a=>{if(a.hash==='#'+name)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current')})
 clearMedia();invalidate();if(name==='round')round();notice('');$('status').textContent='';scrollTo(0,0)
}
async function load(msg=''){
 state=await request('state');sessionStorage.setItem('owner',key);$('key').value='';$('login').hidden=true;$('shell').hidden=false
 initSources();stream();metrics();view();$('status').textContent=msg
}
$('login').onsubmit=e=>{e.preventDefault();key=$('key').value.trim();load().catch(e=>notice(e.message))}
$('logout').onclick=()=>{sessionStorage.removeItem('owner');location.reload()}
action('reload',()=>load('Состояние обновлено'))
window.onhashchange=view
if(key)load().catch(e=>notice(e.message))
