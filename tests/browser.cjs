const { chromium }=require('playwright'),cp=require('node:child_process'),path=require('node:path'),fs=require('node:fs'),assert=require('node:assert/strict')
const root=path.resolve(__dirname,'..')
const python=process.env.PYTHON || (process.platform==='win32'?path.join(root,'.venv','Scripts','python.exe'):'python3')
const dir=fs.mkdtempSync(path.join(require('node:os').tmpdir(),'resender-browser-'))
const service=cp.spawn(python,['-m','tests.ui_server',dir],{cwd:root,windowsHide:true,stdio:['ignore','pipe','inherit']})
;(async()=>{
let b
try{
const port=await new Promise((resolve,reject)=>{service.stdout.once('data',s=>resolve(Number(s.toString().trim())));service.on('exit',()=>reject(Error('server exit')))})
b=await chromium.launch({channel:process.env.BROWSER||'chrome'})
const page=await b.newPage()
page.setDefaultTimeout(5000)
let errors=[];page.on('pageerror',e=>errors.push(String(e)))
const click=s=>page.locator(s).click(),text=s=>page.locator(s).innerText()
const nav=async id=>{await click('nav a[href="#'+id+'"]');await page.waitForSelector('#'+id+':visible')}
// Simulate a signed-in Telegram reader with a slow catalog and reordered dialogs.
const sources=await b.newPage()
sources.setDefaultTimeout(6000)
sources.on('pageerror',e=>errors.push(String(e)))
let catalog,refreshes=0,releaseCatalog
const hold=new Promise(resolve=>{releaseCatalog=resolve})
await sources.route('**/api/state',async route=>{
 const data=await (await route.fetch()).json()
 catalog=structuredClone(data.catalog)
 await route.fulfill({json:{...data,account:true,reader:'online'}})
})
await sources.route('**/api/refresh',async route=>{
 refreshes++
 await route.fulfill({json:{ok:true}})
})
await sources.route('**/api/state?scope=catalog',async route=>{
 await hold
 const result=structuredClone(catalog)
 result.channels.reverse();result.folders.reverse()
 result.channels.find(c=>c.id==='1').name='Журнал обновлён'
 await route.fulfill({json:{account:true,catalog_time:123,reader:'online',catalog:result}})
})
await sources.goto('http://127.0.0.1:'+port+'/#training')
await sources.fill('#key','U'.repeat(36));await sources.click('#login button')
await sources.waitForSelector('#refresh:disabled')
await sources.click('[data-folder="1"]')
await sources.fill('#query','journal')
await sources.click('[data-peer="1"]')
await sources.fill('[data-day="1"]','2026-07-16')
releaseCatalog()
await sources.waitForSelector('#refresh:enabled')
assert.equal(refreshes,1)
assert.equal(await sources.inputValue('#query'),'journal')
assert.match(await sources.locator('[data-folder][aria-pressed=true]').innerText(),/Фото/)
assert.match(await sources.locator('.tile[aria-pressed=true]').innerText(),/Журнал обновлён/)
assert.equal(await sources.inputValue('[data-day="2"]'),'2026-07-16')
await sources.click('#refresh')
await sources.waitForSelector('#refresh:enabled')
assert.equal(refreshes,2)
assert.equal(await sources.inputValue('[data-day="2"]'),'2026-07-16')
await sources.click('#undo')
await sources.click('#externalTab')
await sources.waitForSelector('#sourceStart:visible')
assert.equal(refreshes,2)
await sources.click('nav a[href="#quality"]')
await sources.waitForSelector('#quality:visible')
await sources.click('nav a[href="#sources"]')
await sources.waitForSelector('#refresh:enabled')
assert.equal(refreshes,3)
await sources.route('**/api/state?scope=catalog',route=>route.fulfill({
 json:{account:true,catalog_time:0,reader:'OSError',reader_retry_at:0}
}),{times:1})
await sources.click('#refresh')
await sources.waitForSelector('#refresh:enabled')
assert.match(await sources.locator('#reader').innerText(),/Не удалось/)
await sources.click('#refresh')
await sources.waitForSelector('#refresh:enabled')
assert.equal(refreshes,5)
assert.match(await sources.locator('#reader').innerText(),/Список обновлён/)
await sources.close()
// A policy-only save must preserve the existing channels and the initial start mode.
const policyPage=await b.newPage()
policyPage.setDefaultTimeout(5000)
policyPage.on('pageerror',e=>errors.push(String(e)))
let liveUnread=false,revision=7,legacy=false
const policyWrites=[]
await policyPage.route('**/api/state',async r=>{
 const data=await (await r.fetch()).json()
 const snapshot={...data,live_unread:liveUnread,rev:revision,sources:['0','1']}
 if(legacy)delete snapshot.live_unread
 await r.fulfill({json:snapshot})
})
await policyPage.route('**/api/sources',r=>{
 const body=r.request().postDataJSON()
 policyWrites.push(body)
 if(body.rev!==revision)return r.fulfill({status:409,body:'Список изменился'})
 if('live_unread' in body)liveUnread=body.live_unread
 revision++
 return r.fulfill({json:{ok:true}})
})
await policyPage.goto('http://127.0.0.1:'+port+'/#sources')
await policyPage.fill('#key','U'.repeat(36));await policyPage.click('#login button')
const unread=policyPage.getByRole('checkbox',{name:'Только непрочитанные на момент сбора'})
await unread.waitFor()
assert.equal(await unread.isChecked(),false)
assert.match(await policyPage.locator('#liveUnreadStatus').innerText(),/выключено/)
await unread.check()
assert(await policyPage.isEnabled('#apply'))
assert(await policyPage.isEnabled('#undo'))
await policyPage.click('#undo')
assert.equal(await unread.isChecked(),false)
assert(await policyPage.isDisabled('#apply'))
assert.equal(policyWrites.length,0)
await unread.check()
await policyPage.click('#apply')
await policyPage.waitForSelector('#liveUnreadStatus >> text=включено')
assert.deepEqual(policyWrites[0],{ids:['0','1'],rev:7,start:'unread',live_unread:true})
await policyPage.reload()
await unread.waitFor()
assert(await unread.isChecked())
assert(await policyPage.isDisabled('#apply'))
for(const width of [320,375,768,1280]){
 await policyPage.setViewportSize({width,height:850})
 assert(await policyPage.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
}
await policyPage.click('#trainingTab')
await policyPage.waitForSelector('#dateTools:visible')
assert(await policyPage.locator('#liveUnreadSettings').isHidden())
await policyPage.click('#externalTab')
await unread.waitFor()
await unread.uncheck()
await policyPage.selectOption('#sourceStart','date')
await policyPage.fill('#sourceDay','')
assert(await policyPage.isEnabled('#apply'))
await policyPage.route('**/api/sources',r=>r.fulfill({status:409,body:'Список изменился'}),{times:1})
await policyPage.click('#apply')
await policyPage.waitForSelector('#alert >> text=Список изменился')
assert.equal(await unread.isChecked(),false)
assert.match(await policyPage.locator('#liveUnreadStatus').innerText(),/включено/)
await policyPage.click('#apply')
await policyPage.waitForSelector('#liveUnreadStatus >> text=выключено')
assert.deepEqual(policyWrites[1],{ids:['0','1'],rev:8,start:'date',live_unread:false})
await policyPage.click('[data-peer="2"]')
await policyPage.click('#apply')
await policyPage.waitForFunction(()=>document.querySelector('#note').textContent==='Список сохранён')
assert.equal('live_unread' in policyWrites[2],false)
legacy=true
await policyPage.reload()
await policyPage.waitForSelector('.tile')
assert(await policyPage.locator('#liveUnreadSettings').isHidden())
await policyPage.close()
await page.goto('http://127.0.0.1:'+port)
await page.fill('#key','U'.repeat(36));await click('#login button')
await page.waitForSelector('.tile')
await page.route('**/api/avatar/0/12345',async route=>{
 assert.equal(route.request().headers().authorization,'Bearer '+'U'.repeat(36))
 await route.fulfill({contentType:'image/png',body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=','base64')})
})
assert(await page.locator('#dateTools').isHidden())
assert.equal(await page.inputValue('#sourceStart'),'unread')
assert.match(await text('#pickInfo'),/Telegram отметит прочитанными/)
assert(await page.locator('#startDay').isHidden())
await page.selectOption('#sourceStart','date')
assert(await page.locator('#sourceDay').isVisible())
await page.fill('#sourceDay','2026-07-16')
await page.waitForFunction(()=>document.querySelector('.av img')?.naturalWidth>0)
await click('#connect');await page.waitForSelector('#qrImage:visible')
await page.waitForFunction(()=>document.getElementById('qrImage').naturalWidth>0)
await page.keyboard.press('Escape')
await page.waitForSelector('#authBox',{state:'hidden'})
await click('[data-check="1"]');await click('[data-check="2"]')
assert.match(await text('#selectedCount'),/4$/)
await click('[data-peer="2"]')
for (let i of [1,2])assert(await page.locator('[data-check="'+i+'"]').evaluate(e=>e.indeterminate))
await page.fill('#query','@studio');await page.locator('.tile').press('Space')
await page.fill('#sourceDay','')
assert(await page.locator('#apply').isDisabled())
await page.fill('#sourceDay','2026-07-16')
await click('#apply');await page.waitForSelector('#note:not(:empty)')
await page.reload();await page.waitForSelector('.tile')
assert.equal(await page.locator('.sourceBadge').count(),4)
assert.match(await page.locator('.sourceBadge').first().innerText(),/16\.07\.2026/)
await page.selectOption('#sourceStart','connected')
assert.match(await text('#pickInfo'),/после сохранения/)
assert(await page.locator('#apply').isDisabled())
await page.selectOption('#sourceStart','date')
assert.match(await text('#selectedCount'),/4$/)
for (let width of [320,375,768,1280,1920]){
 await page.setViewportSize({width,height:900})
 for(let id of ['sources','round','quality','batch','review','stream']){
 await nav(id)
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),width+' '+id)
 if(process.env.SHOTS&&['sources','round'].includes(id)){
  for(const colorScheme of ['light','dark']){
   await page.emulateMedia({colorScheme})
   await page.screenshot({path:path.join(process.env.SHOTS,id+width+(colorScheme==='dark'?'-dark':'')+'.png')})
  }
  await page.emulateMedia({colorScheme:'light'})
 }
 }}
await nav('round')
assert.match(await text('#roundCount'),/0 из 50/)
assert.equal(await page.locator('#roundBar').evaluate(e=>e.max),50)
const vote=value=>click('#grid [data-vote="'+value+'"]')
const frame=n=>click('#frames button:nth-child('+n+')')
const series=x=>page.selectOption('#series',x)
assert(await page.isChecked('#fast'))
await click('#fast')
const waitingFixture=await page.evaluate(()=>state.current)
const saved=[]
await page.route('**/api/review',async route=>{
 saved.push(route.request().postDataJSON())
 await route.fulfill({json:{}})
})
await page.evaluate(()=>{
 const p=state.current
 p.id='ten'
 p.items=Array.from({length:10},(_,i)=>({...p.items[i%4],pos:2*i+1}))
 p.groups=Array(10).fill('?')
 view()
})
await page.waitForFunction(()=>[...document.querySelectorAll('#frames img')].filter(i=>i.naturalWidth).length===10)
const thumbAt=n=>page.locator('#frames button:nth-child('+n+')')
const shootMenu=page.locator('#shootMenu')
const menuOn=async target=>{
 await target.click({button:'right'})
 assert(await shootMenu.isVisible())
 assert(await shootMenu.evaluate(el=>{
  const r=el.getBoundingClientRect()
  return r.left>=0&&r.top>=0&&r.right<=innerWidth&&r.bottom<=innerHeight
 }))
}
const cycle=async (target,group)=>{
 await target.dblclick()
 assert.equal(await page.inputValue('#series'),group)
 assert(await page.locator('#zoom').isHidden())
}
await menuOn(thumbAt(10))
assert.equal(await page.locator('#previous,#next').count(),0)
assert.equal(await text('#shootMenu [aria-checked=true]'),'Неясно')
assert.equal(await shootMenu.locator('button').count(),12)
if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'shoot.png')})
await shootMenu.getByText('Серия J',{exact:true}).click()
assert(await shootMenu.isHidden())
assert.match(await thumbAt(10).getAttribute('aria-label'),/Серия J/)
assert.equal(await page.inputValue('#series'),'?')
assert.match(await text('#position'),/1 из 10/)
for(const group of ['?','-','A','B'])await cycle(thumbAt(10),group)
await menuOn(thumbAt(10))
await page.keyboard.press('1')
await page.keyboard.press('Escape')
assert(await shootMenu.isHidden())
assert(await thumbAt(10).evaluate(el=>el===document.activeElement))
await frame(1)
const bigPhoto=page.locator('#viewer .expand:visible')
await cycle(bigPhoto,'-')
// A second press held for longer than the zoom delay must not interrupt a drag.
await bigPhoto.click()
await page.mouse.down()
await page.waitForTimeout(450)
assert(await page.locator('#zoom').isHidden())
const heldBox=await bigPhoto.boundingBox()
await page.mouse.move(heldBox.x+heldBox.width/2,heldBox.y+5)
await page.mouse.up()
await frame(1)
await menuOn(bigPhoto)
await page.keyboard.press('Home')
await page.keyboard.press('ArrowDown')
await page.keyboard.press('Enter')
assert.equal(await page.inputValue('#series'),'A')
assert(await page.evaluate(()=>draft.votes.every(v=>v===null)))
assert.equal(saved.length,0)
await vote(1);await frame(2);await vote(-1);await series('B')
await frame(3);await vote(0);await series('C')
for(const width of [320,375,768,1280,1920]){
 await page.setViewportSize({width,height:width===375?812:900})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),width+' album')
 assert.equal(await page.locator('#frames button:visible').count(),10)
 await menuOn(thumbAt(10))
 if(process.env.SHOTS&&width===375)await page.screenshot({path:path.join(process.env.SHOTS,'shoot375.png')})
 await click('#position')
 assert(await shootMenu.isHidden())
 if(process.env.SHOTS){
  if(width===375){
   await page.locator('#grid').evaluate(el=>el.scrollIntoView({block:'start'}))
   await page.screenshot({path:path.join(process.env.SHOTS,'compact375.png')})
  }
  for(const colorScheme of ['light','dark']){
   await page.emulateMedia({colorScheme})
   await page.screenshot({path:path.join(process.env.SHOTS,'album'+width+(colorScheme==='dark'?'-dark':'')+'.png'),fullPage:true})
  }
 }
}
await page.emulateMedia({colorScheme:'light'})
await page.setViewportSize({width:1280,height:900})
await page.setViewportSize({width:640,height:450})
await nav('sources')
assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
await nav('round')
assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'album200.png'),fullPage:true})
await page.setViewportSize({width:1280,height:900})
await click('#allDifferent')
assert.equal(await page.inputValue('#series'),'-')
assert.equal(await page.locator('#frames button[aria-label*="Отдельно"]').count(),10)
await click('#allDifferent')
assert.equal(await page.inputValue('#series'),'C')
await click('#allDifferent')
await cycle(thumbAt(3),'A')
await menuOn(thumbAt(1))
await shootMenu.getByText('Серия A',{exact:true}).click()
assert.equal(await text('#allDifferent'),'Все разные')
await frame(1)
await nav('quality');await nav('round')
assert.equal(await page.inputValue('#series'),'A')
await click('#save')
assert.match(await text('#position'),/4 из 10/)
assert.equal(saved.length,0)
for(let i=4;i<=10;i++){await frame(i);await vote(i%2)}
let resume
const pending=new Promise(r=>{resume=r})
await page.route('**/api/review',async route=>{await pending;await route.fulfill({status:503})},{times:1})
await click('#save')
await page.waitForSelector('#grid[inert]',{state:'attached'})
resume()
await page.waitForSelector('#alert:visible')
assert.equal(await page.locator('#grid').evaluate(e=>e.inert),false)
assert.equal(await page.locator('#grid [aria-pressed=true]').innerText(),'Пропустить')
await click('#save')
await page.waitForSelector('#frames button:nth-child(4):last-child')
assert.deepEqual(saved[0].groups,['A','-','A','-','-','-','-','-','-','-'])
assert.deepEqual(saved[0].votes,[1,-1,0,0,1,0,1,0,1,0])
await page.evaluate(()=>{
 const p=state.current
 p.id='solo';p.items=p.items.slice(0,1);p.groups=['B'];view()
})
for(const id of ['#frames','#series','#allDifferent','#browse'])assert(await page.locator(id).isHidden())
await click('#viewer .expand:visible');await page.waitForSelector('#zoom:visible');await page.keyboard.press('Escape')
await vote(1);await click('#save')
await page.waitForSelector('#frames button:nth-child(4)')
assert.deepEqual(saved[1].groups,['-'])
assert.equal(saved.length,2)
// Telegram animations can arrive as MP4 previews even with an image/gif source.
const clip=cp.execFileSync('ffmpeg',[
 '-v','error','-f','lavfi','-i','testsrc2=size=160x90:rate=12','-t','1',
 '-c:v','libx264','-pix_fmt','yuv420p','-movflags','frag_keyframe+empty_moov','-f','mp4','pipe:1'
],{windowsHide:true})
// A real MP4 served by the isolated app, including an authenticated range seek.
const streamKey='f'.repeat(64)
const mediaUrl='**/api/media/'+streamKey
await page.route(mediaUrl,r=>r.fulfill({contentType:'video/mp4',body:clip}))
const streams=[]
const observe=r=>{if(r.url().includes('/api/play/'))streams.push([r.status(),r.request().headers().range])}
page.on('response',observe)
const savedMedia=await page.evaluate(()=>structuredClone(state.current))
await page.evaluate(k=>{
 const p=state.current
 p.id='stream-album'
 p.items[1]={...p.items[1],kind:'video',key:k,mime:'video/mp4',stream:true}
 view()
},streamKey)
await page.waitForSelector('#viewer .expand:visible')
assert.equal(streams.length,0)
await frame(2)
await page.waitForFunction(()=>{
 const v=document.querySelector('#viewer video')
 return v.duration===300&&v.muted&&!v.paused&&v.currentTime>0
})
assert.match(await text('#viewer .clipNote'),/5:00 из 5:17/)
await page.locator('#viewer .playbar input').evaluate(el=>{
 el.value=270;el.dispatchEvent(new Event('input'))
})
await page.waitForFunction(()=>{
 const v=document.querySelector('#viewer video')
 return !v.seeking&&v.currentTime>270&&v.readyState>=2
})
assert(streams.some(([status,range])=>status===206&&range.startsWith('bytes=')),JSON.stringify(streams))
if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'stream300.png')})
await frame(3)
assert(await page.locator('#viewer video').evaluate(v=>v.paused&&v.src.startsWith('blob:')))
await frame(2)
await page.waitForFunction(()=>document.querySelector('#viewer video').currentTime>=270)
await page.evaluate(s=>{state.current=s;view()},savedMedia)
page.off('response',observe)
await page.unroute(mediaUrl)
let fail=true
await page.route('**/api/media/test-*',async route=>{
 if(fail&&route.request().url().endsWith('test-video')){
  fail=false;await route.fulfill({status:503});return
 }
 await route.fulfill({contentType:'video/mp4',body:clip})
})
await page.evaluate(()=>{
 const p=state.current
 p.id='mixed'
 p.items[1]={...p.items[1],key:'test-gif',mime:'image/gif',kind:'animation'}
 p.items[2]={...p.items[2],key:'test-video',mime:'video/mp4',kind:'video'}
 view()
})
await vote(1)
await page.waitForSelector('#viewer .expand:visible')
const client=await page.context().newCDPSession(page)
await client.send('Emulation.setTouchEmulationEnabled',{enabled:true})
const rect=await page.locator('#viewer').boundingBox()
for(const [type,dx] of [['touchStart',180],['touchMove',90],['touchEnd',0]]){
 await client.send('Input.dispatchTouchEvent',{type,touchPoints:dx?[{x:rect.x+dx,y:rect.y+80}]:[]})
}
await page.waitForSelector('#viewer video:visible')
await client.send('Emulation.setTouchEmulationEnabled',{enabled:false})
assert.match(await text('#position'),/GIF 2/)
const playing=()=>page.waitForFunction(()=>{
 const v=document.querySelector('#viewer > div:not([hidden]) video')
 return v?.muted&&v.loop&&!v.paused&&v.currentTime>0
})
await playing()
await click('#viewer .togglePlay:visible')
assert(await page.locator('#viewer video:visible').evaluate(v=>v.paused))
await click('#viewer .sound:visible')
assert(await page.locator('#viewer video:visible').evaluate(v=>!v.muted))
await click('#viewer .screen:visible')
await page.waitForFunction(()=>!document.querySelector('#viewer video').paused)
await vote(0);await frame(3)
assert(await page.locator('#viewer video').first().evaluate(v=>v.paused))
await page.waitForSelector('#viewer button:has-text("Повторить")')
assert(await page.locator('#grid [data-vote="1"]').isDisabled())
assert(await page.locator('#grid [data-vote="-1"]').isDisabled())
await vote(0)
await click('#viewer button:has-text("Повторить")')
await page.waitForFunction(()=>document.querySelector('#viewer > div:not([hidden]) video')?.readyState>=1)
await playing()
await click('#fast')
for(const width of [320,375,768,1280,1920]){
 await page.setViewportSize({width,height:width===375?812:900})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),width+' player')
 if(process.env.SHOTS){
  for(const colorScheme of ['light','dark']){
   await page.emulateMedia({colorScheme})
   await page.screenshot({path:path.join(process.env.SHOTS,'player'+width+(colorScheme==='dark'?'-dark':'')+'.png'),fullPage:true})
  }
  await page.emulateMedia({colorScheme:'light'})
 }
}
await page.setViewportSize({width:1280,height:900})
await click('#fast')
await vote(-1);await frame(4);await vote(1)
await click('#save');await page.waitForFunction(()=>state.current?.id==='fixture')
assert.deepEqual(saved[2].votes,[1,0,-1,1])
assert.deepEqual(saved[2].groups,['A','A','-','?'])
// Quick mode. Use isolated inputs and intercept all writes until the fixture's final round.
await click('#fast')
await page.waitForSelector('#grid [data-vote="1"]:enabled')
const drag=async(dx,dy=0)=>{
 const box=await page.locator('#viewer').boundingBox()
 const x=box.x+box.width/2,y=box.y+box.height/2
 await page.mouse.move(x,y)
 await page.mouse.down()
 await page.mouse.move(x+dx,y+dy,{steps:6})
 await page.mouse.up()
}
await drag(10,90)
assert.match(await text('#position'),/1 из 4/)
assert(await page.locator('#zoom').isHidden())
await client.send('Emulation.setTouchEmulationEnabled',{enabled:true})
const photoBox=await page.locator('#viewer').boundingBox()
for(const [type,dx] of [['touchStart',80],['touchMove',190],['touchEnd',0]]){
 await client.send('Input.dispatchTouchEvent',{type,touchPoints:dx?[{x:photoBox.x+dx,y:photoBox.y+90}]:[]})
}
await client.send('Emulation.setTouchEmulationEnabled',{enabled:false})
assert.match(await text('#position'),/2 из 4/)
assert(await page.locator('#zoom').isHidden())
await page.keyboard.press('ArrowRight')
await page.keyboard.down('1');await page.keyboard.down('1');await page.keyboard.up('1')
assert.match(await text('#position'),/4 из 4/)
await page.locator('#grid [data-vote="0"]').dblclick()
assert.match(await text('#position'),/2 из 4/)
assert(await page.locator('#cancelVote').isHidden())
await series('C')
await vote(1)
await page.waitForSelector('#cancelVote:visible')
await thumbAt(1).click({button:'right'})
assert(await shootMenu.isHidden())
await thumbAt(1).dblclick()
assert(await page.evaluate(()=>!!pendingVote&&draft.votes[1]===1&&draft.groups[0]==='A'))
await page.keyboard.press('Escape')
assert(await page.locator('#cancelVote').isHidden())
assert.equal(await page.locator('#grid [aria-pressed=true]').count(),0)
assert.equal(saved.length,3)
await page.keyboard.press('3')
await page.waitForSelector('#cancelVote:visible')
await click('#cancelVote')
await vote(-1)
await page.waitForFunction(()=>document.querySelector('#frames button')?.dataset.mark==='null')
assert.deepEqual(saved[3].votes,[1,-1,-1,0])
assert.deepEqual(saved[3].groups,['A','C','-','?'])
await page.evaluate(()=>{
 const p=state.current
 p.id='quick-video';p.items=[{...p.items[0],key:'test-video',mime:'video/mp4',kind:'video'}]
 p.groups=['?'];view()
})
await playing()
if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'soloVideo.png'),fullPage:true})
await click('#viewer .togglePlay')
await page.locator('#viewer input').press('End')
await page.waitForFunction(()=>document.querySelector('#viewer video').currentTime>0.8)
assert.equal(saved.length,4)
await click('#viewer .wide')
await page.waitForFunction(()=>document.fullscreenElement)
await click('#viewer .wide')
await page.waitForFunction(()=>!document.fullscreenElement)
await page.route('**/api/state?scope=round',route=>route.fulfill({status:503}),{times:1})
await drag(-120)
await page.waitForSelector('#cancelVote:visible')
await page.keyboard.press('ArrowRight')
await click('#cancelVote')
assert(await page.locator('#grid [data-vote="-1"]').isEnabled(),'cancel after last arrow')
await drag(-120)
await page.waitForSelector('#save:visible')
assert.match(await text('#save'),/Загрузить следующий/)
assert.deepEqual(saved[4].votes,[-1])
assert.deepEqual(saved[4].groups,['-'])
await click('#save')
await page.waitForFunction(()=>state.current?.id==='fixture')
assert.equal(saved.length,5)
await page.waitForSelector('#grid [data-vote="1"]:enabled')
await click('#fast')
await page.evaluate(()=>{
 const p=state.current
 p.id='blocked';p.items=[{...p.items[0],key:'test-video',kind:'video'}];p.groups=['-']
 const play=HTMLMediaElement.prototype.play
 HTMLMediaElement.prototype.play=function(){
  HTMLMediaElement.prototype.play=play
  return Promise.reject(new DOMException('Blocked','NotAllowedError'))
 }
 view()
})
await page.waitForSelector('#viewer .screen span:visible')
await click('#viewer .screen')
await playing()
await page.route('**/api/review',route=>route.fulfill({status:409,body:'Сверка устарела'}),{times:1})
await vote(1);await click('#save')
await page.waitForFunction(()=>document.getElementById('save').textContent==='Обновить сверку')
await click('#save')
await page.waitForFunction(()=>state.current?.id==='fixture')
assert.equal(saved.length,5)
await page.unroute('**/api/review')
// Previews are available before the previous review reaches the server.
const deck=waitingFixture.items.map((item,i)=>({id:'deck'+i,items:[item],revision:0,groups:['-']}))
const deckState=i=>({round:1,round_limit:50,reviewed:i,panel:['fixture-cpu'],total:4,
 current:deck[i],upcoming:deck.slice(i+1,i+3)})
const fixtureState=await page.evaluate(()=>({current:state.current,upcoming:state.upcoming,reviewed:state.reviewed,total:state.total}))
const coldRequests=[],deckWrites=[]
const trackDeck=r=>{coldRequests.push(r.request().url());return r.continue()}
await page.route('**/api/media/**',trackDeck)
let releaseFirst
const stalled=new Promise(r=>{releaseFirst=r})
await page.route('**/api/review',async route=>{
 const payload=route.request().postDataJSON()
 deckWrites.push(payload)
 if(deckWrites.length===1)await stalled
 if(deckWrites.length===3){await route.fulfill({status:503});return}
 await route.fulfill({json:{ok:true,review_state:deckState(deckWrites.length)}})
})
await page.check('#fast')
await page.evaluate(s=>{Object.assign(state,s);view()},deckState(0))
const warmReady=async()=>{
 await page.waitForFunction(()=>warmMedia.size===2)
 assert(await page.evaluate(async()=>(await Promise.all([...warmMedia.values()].map(e=>e.blob))).every(b=>b&&b.size>0)))
}
await warmReady()
assert.equal(coldRequests.filter(s=>s.includes('?warm=1')).length,2,JSON.stringify(coldRequests))
await vote(1)
await page.waitForFunction(()=>state.current.id==='deck1'&&currentSlide()?.dataset.ready==='true')
assert.equal(deckWrites.length,0)
await click('#cancelVote')
assert.equal(await page.evaluate(()=>state.current.id),'deck0')
assert.equal(await page.locator('#grid [aria-pressed=true]').count(),0)
await warmReady()
await vote(-1)
await page.waitForFunction(()=>state.current.id==='deck1'&&currentSlide()?.dataset.ready==='true')
await vote(0)
await page.waitForFunction(()=>reviewQueue[0]?.sending)
releaseFirst()
await page.waitForFunction(()=>state.current.id==='deck2'&&currentSlide()?.dataset.ready==='true')
assert.equal(coldRequests.filter(s=>s.endsWith(deck[1].items[0].key)).length,0)
await page.waitForFunction(()=>state.reviewed===2&&!lastReview())
assert.deepEqual(deckWrites.map(p=>[p.id,p.votes]),[['deck0',[-1]],['deck1',[0]]])
await vote(1)
await page.waitForFunction(()=>state.current.id==='deck3')
await page.waitForSelector('#alert:visible')
assert.equal(await page.evaluate(()=>state.current.id),'deck2')
assert.equal(await text('#grid [aria-pressed=true]'),'Да')
assert(await page.locator('#save').isVisible())
await page.unroute('**/api/review')
// A queued decision survives zoom as a draft and cannot spill onto a reordered post.
for(const successor of [1,2]){
 let release
 const held=new Promise(r=>{release=r})
 await page.route('**/api/review',async route=>{
  await held
  await route.fulfill({json:{ok:true,review_state:deckState(successor)}})
 })
 await page.evaluate(s=>{draft=null;Object.assign(state,s);view()},deckState(0))
 await vote(1)
 await page.waitForFunction(()=>state.current.id==='deck1'&&currentSlide()?.dataset.ready==='true')
 // No further ready post: a final click must wait for the in-flight save.
 await page.evaluate(()=>{state.upcoming=[]})
 await vote(-1)
 await page.waitForFunction(()=>lastReview()?.sending&&lastReview().intent)
 if(successor===1)await click('#viewer .expand:visible')
 release()
 await page.waitForFunction(()=>!lastReview())
 assert.equal(await page.evaluate(()=>state.current.id),'deck'+successor)
 if(successor===1){
  await page.keyboard.press('Escape')
  assert.equal(await text('#grid [aria-pressed=true]'),'Нет')
  assert(await page.locator('#save').isVisible())
 }else{
  assert.equal(await page.locator('#grid [aria-pressed=true]').count(),0)
  assert.match(await text('#alert'),/Очередь изменилась/)
 }
 await page.unroute('**/api/review')
}
await page.unroute('**/api/media/**',trackDeck)
// Six rapid decisions before the server acknowledges the first. Keep one POST
// in flight and never apply the tail to reordered posts or lose failed drafts.
const burst=Array.from({length:19},(_,i)=>({...deck[0],id:'burst'+i,items:[{...deck[0].items[0],key:'burst-'+i}]}))
const burstState=i=>({...deckState(i),total:burst.length,current:burst[i],upcoming:burst.slice(i+1,i+17)})
const tiny=fs.readFileSync(path.join(dir,'previews',deck[0].items[0].key))
let activeWarm=0,maxWarm=0
const cold=[]
await page.route('**/api/media/burst-*',async route=>{
 const url=route.request().url()
 if(url.endsWith('?warm=1')){
  maxWarm=Math.max(maxWarm,++activeWarm)
  await new Promise(resolve=>setTimeout(resolve,30))
  activeWarm--
 }else cold.push(url)
 await route.fulfill({contentType:'image/webp',body:tiny})
})
for(const outcome of ['ok','error','changed']){
 let resume,releaseSecond
 const barrier=new Promise(r=>{resume=r})
 const secondBarrier=new Promise(r=>{releaseSecond=r})
 const written=[]
 await page.route('**/api/review',async route=>{
  const {id,votes}=route.request().postDataJSON()
  written.push([id,votes[0]])
  if(written.length===1)await barrier
  if(written.length===2&&outcome==='ok')await secondBarrier
  if(written.length===2&&outcome==='error'){await route.fulfill({status:503});return}
  const next=outcome==='changed'?9:Number(id.slice(5))+1
  await route.fulfill({json:{ok:true,review_state:burstState(next)}})
 })
 await page.evaluate(s=>{
  savedDrafts.clear();draft=null;Object.assign(state,s);view()
  voteMs=3000;previewMs=300;lastVoteAt=0
 },burstState(0))
 await page.waitForFunction(()=>warmMedia.size===6&&!warmActive.size)
 await page.evaluate(()=>{voteMs=200;prefetch()})
 await page.waitForFunction(()=>warmMedia.size===16&&!warmActive.size)
 // Count concurrent requests before any cancellations from undo and navigation.
 if(outcome==='ok')assert(maxWarm<=4,'warm parallelism '+maxWarm)
 for(let i=0;i<6;i++){
  await vote(i%3-1)
  await page.waitForFunction(i=>state.current.id==='burst'+i&&currentSlide()?.dataset.ready==='true',i+1)
 }
 assert(!cold.some(url=>/burst-[1-4]$/.test(url)),cold)
 cold.length=0
 assert.deepEqual(written,[['burst0',-1]])
 assert.equal(await page.evaluate(()=>reviewQueue.length),6)
 assert.equal(await page.evaluate(()=>state.reviewed),0)
 await click('#cancelVote')
 assert.equal(await page.evaluate(()=>state.current.id),'burst5')
 await vote(1)
 await page.waitForFunction(()=>state.current.id==='burst6'&&currentSlide()?.dataset.ready==='true')
 await vote(0)
 assert.equal(await page.evaluate(()=>reviewQueue.length),6)
 resume()
 if(outcome==='ok'){
  await page.waitForFunction(()=>state.current.id==='burst7'&&state.reviewed===1)
  releaseSecond()
 }
 await page.waitForFunction(()=>!lastReview())
 if(outcome==='ok'){
  assert.deepEqual(written,Array.from({length:7},(_,i)=>['burst'+i,i===6?0:i%3-1]))
  assert.equal(await page.evaluate(()=>state.current.id),'burst7')
 }else if(outcome==='error'){
  assert.equal(written.length,2)
  assert.equal(await page.evaluate(()=>state.current.id),'burst1')
  assert.equal(await text('#grid [aria-pressed=true]'),'Пропустить')
  assert(await page.locator('#save').isVisible())
  await click('#save')
  await page.waitForFunction(()=>state.current.id==='burst2')
  assert.equal(await text('#grid [aria-pressed=true]'),'Да')
  assert(await page.locator('#save').isVisible())
 }else{
  assert.equal(written.length,1)
  assert.equal(await page.evaluate(()=>state.current.id),'burst9')
  assert.match(await text('#alert'),/Очередь изменилась/)
 }
 await page.unroute('**/api/review')
 await page.waitForFunction(()=>!warmActive.size)
 cold.length=0
}
// Long albums must leave room for previewing later posts. Keep a group-only
// edit if the previous POST fails, including across undo of the transition.
const albums=burstState(0)
albums.upcoming=albums.upcoming.map((p,i)=>({...p,groups:Array(10).fill('-'),
 items:Array.from({length:10},(_,j)=>({...p.items[0],key:'burst-album-'+i+'-'+j,pos:j+1}))}))
await page.evaluate(s=>{
 savedDrafts.clear();draft=null;Object.assign(state,s);view();voteMs=200
},albums)
await page.waitForFunction(()=>warmMedia.size===24&&!warmActive.size)
assert(await page.evaluate(()=>state.upcoming.every(p=>warmMedia.has(p.items[0].key))))
assert(await page.evaluate(()=>[...warmMedia.values()].reduce((n,e)=>n+e.bytes,0)<=warmBudget))
let failAlbum
const pauseAlbum=new Promise(r=>{failAlbum=r})
await page.route('**/api/review',async r=>{await pauseAlbum;await r.fulfill({status:503})})
await vote(1)
await click('#allSame')
await page.waitForFunction(()=>lastReview()?.sending)
failAlbum()
await page.waitForFunction(()=>!lastReview())
assert.equal(await page.evaluate(()=>state.current.id),'burst0')
await page.unroute('**/api/review')
await page.evaluate(()=>{draft=null;view()})
for(let attempt=0;attempt<2;attempt++){
 await vote(1)
 await page.waitForFunction(()=>state.current.id==='burst1')
 assert.equal(await page.locator('#frames button[aria-label*="Серия A"]').count(),10)
 await click('#cancelVote')
}
await page.unroute('**/api/media/burst-*')
await page.evaluate(()=>savedDrafts.clear())

await page.evaluate(s=>{Object.assign(state,s);view()},fixtureState)
await page.waitForSelector('#grid [data-vote="1"]:enabled')
await click('#allSame')
assert.equal(await page.locator('#frames button[aria-label*="Серия A"]').count(),4)
await click('#allSame')
assert.equal(await page.locator('#frames button[aria-label*="Серия A"]').count(),2)
await page.uncheck('#fast')
let closeCalls=0
page.on('request',r=>{if(r.url().endsWith('/api/close'))closeCalls++})
page.on('dialog',d=>d.accept())
await vote(1)
await page.evaluate(()=>{state.reviewed=1})
await nav('stream');await click('#stream a[href="#collection"]')
await page.waitForFunction(()=>typeof lastFlow!=='undefined'&&lastFlow)
await page.evaluate(()=>renderFlow({...lastFlow,reads:{covered:12,collected:14,confirmed:3,channels:4,errors:{}}}))
assert.match(await text('#steps'),/Прочитано в Telegram\s*12 из 14 постов/)
await page.evaluate(()=>renderFlow(lastFlow))
await click('#limitsBox summary')
await page.fill('[name="round_posts"]','1')
await click('#limitForm button[type="submit"]')
assert.match(await text('#alert'),/Сначала сохраните оценки/)
await nav('round')
assert.equal(await page.locator('#grid [aria-pressed=true]').innerText(),'Да')
await page.evaluate(()=>{state.reviewed=0})
await nav('stream');await click('#stream a[href="#collection"]')
await click('#limitsBox summary')
await click('#limitsBox summary')
await page.fill('[name="round_posts"]','1')
await click('#limitForm button[type="submit"]')
await page.waitForFunction(()=>!document.getElementById('limitsBox').open)
await nav('round')
assert.match(await text('#roundCount'),/0 из 1$/)
assert.equal(await page.locator('#closeRound').count(),0)
await page.waitForSelector('.expand img:visible')
await click('#viewer .expand:visible');await page.waitForSelector('#zoom:visible');await page.keyboard.press('Escape')
await vote(1);await page.keyboard.press('ArrowRight');await vote(-1)
await frame(1);assert.equal(await page.locator('#grid [aria-pressed=true]').innerText(),'Да')
await page.evaluate(()=>document.getElementById('model').replaceChildren())
const cuts={'siglip-cuda-v1':47,'dino-cpu':41,'siglip-dino':46,top20:46,hybrid:47,video:70}
const {video,...limits}=cuts
const names=Object.keys(limits)
const unsafePost='<img src=x onerror=alert(1)>'
const counts={posts:50,shown:30,manual:0,liked_posts:19,found_posts:18,skips:0,views:51,
 selected:20,hits:12,albums:8,exact_albums:4,photo:60,video:20,liked_photo:14,found_photo:13,
 liked_video:6,found_video:6}
const report={round:1,total:50,paired:50,limits,video,active:false,complete:true,
 strategies:Object.fromEntries(names.map(key=>[key,{counts,misses:[{id:unsafePost,positions:[2,4]}],extras:['extra']} ])),
 control:{},calibration:{[unsafePost]:{photo:{cut:0,seen:23,likes:10,selected:23,missed:0},
  video:{cut:null,seen:4,likes:1,selected:null,missed:null}}}}
const shadow={config:{shadow:true},latest:report,rounds:1,totals:Object.fromEntries(names.map(key=>[key,counts]))}
await page.route('**/api/state',async r=>{
 const data=await (await r.fetch()).json()
 await r.fulfill({json:{...data,selection:shadow}})
},{times:1})
await page.route('**/api/state',r=>r.fulfill({status:503}),{times:1})
await frame(3);await vote(1);await frame(4);await click('#fast');await vote(1)
await page.waitForSelector('#prepError:visible')
assert.match(await text('#roundCount'),/1 из 1/)
assert(await page.locator('#grid').isHidden())
await page.waitForSelector('#quality:visible',{timeout:12000})
assert.equal(await page.locator('#model option[value="fixture-cpu"]').count(),1)
assert.equal(await page.evaluate(()=>document.activeElement.id),'resultTitle')
assert.equal(new URL(page.url()).hash,'#quality')
assert.match(await text('#resultTitle'),/Итоги раунда 1/)
assert.match(await text('#resultVotes'),/Понравилось · 3/)
assert.match(await text('#resultVotes'),/Не понравилось · 1/)
assert.equal(closeCalls,0)
assert.match(await text('#shadowSummary'),/Раунд 1 .*50 из 50/)
assert.equal(await page.locator('#shadowStrategies details').count(),5)
assert.match(await text('#shadowStrategies'),/Сохранено · 19 из 20 · 95%.*Экономия · 20 · 40%/s)
assert.match(await text('#shadowStrategies'),/Видно · 51 .*Предложено · 20 .*Совпало · 12/)
assert.match(await text('#shadowStrategies'),/Состав альбомов · 4 из 8 · 50%/)
assert.match(await text('#shadowStrategies'),/Фото · 13 из 14.*Видео и GIF · 6 из 6/s)
assert.match(await text('#pilotRounds'),/1 из 10/)
assert.doesNotMatch(await text('#pilotResults'),/Оба ориентира достигнуты/)
await page.locator('#shadowStrategies summary').first().click()
assert((await text('#shadowStrategies')).includes(unsafePost+' · позиции 2, 4'))
assert.match(await text('#shadowStrategies'),/Лишний · extra/)
await click('#shadowCalibration summary')
assert.match(await text('#shadowCalibration'),/Оценок · 23 .*Лайков · 10.*Порог · 0.*Недостаточно данных/s)
assert.equal(await page.locator('#shadowReport img').count(),0)
const setShadow=selection=>page.evaluate(s=>{state.selection=s;metrics()},selection)
await setShadow({...shadow,rounds:10})
assert.match(await text('#pilotResults'),/Оба ориентира достигнуты/)
assert.equal(await page.inputValue('#mode'),'closed')
const control={...counts,posts:4,shown:2,liked_photo:1,found_photo:1,liked_video:0,found_video:0}
await setShadow({...shadow,rounds:0,latest:{...report,active:true,complete:false,
 control:Object.fromEntries(names.map(key=>[key,control]))}})
await click('#shadowControl summary')
assert.match(await text('#shadowControl'),/Открыто · 2 из 4/)
assert.match(await text('#shadowSummary'),/Вне пилота/)
assert.match(await text('#pilotRounds'),/0 из 10/)
await setShadow({...shadow,rounds:0,latest:{...report,paired:0,complete:false}})
assert.match(await text('#shadowStrategies'),/Нет постов/)
assert(await page.locator('#shadowControl').isHidden())
await setShadow({...shadow,latest:null})
assert.match(await text('#shadowSummary'),/после закрытия раунда/)
await setShadow(undefined)
assert(await page.locator('#shadowReport').isHidden())
await setShadow(shadow)
await page.selectOption('#resultScope','all')
assert.match(await text('#resultTitle'),/Сравнение моделей/)
await page.selectOption('#resultScope','last')
await click('#filters button:has-text("Видео")')
assert.match(await text('#scores'),/Нет оценок/)
await click('#filters button:has-text("Все")')
assert.match(await text('#scores'),/fixture-cpu/)
const savedResult=await page.evaluate(()=>state.last_result)
await page.evaluate(()=>{
 const metricsByVersion={}
 for(const [index,name] of ['clip-b32','figures-dino','siglip2-base','r2plus1d-18','swin3d-t','clap-htsat','ensemble'].entries()){
  metricsByVersion[name+'-v4-20261227']=Array.from({length:93},(_,i)=>[i%3===0?(i+index*7)/140:i/93,i%3===0?1:-1,'photo'])
 }
 state.last_result={summary:{round:1,posts:50,yes:31,no:62,skip:0},metrics:metricsByVersion}
 metrics()
})
for(const width of [320,375,640,768,1280,1920]){
 await page.setViewportSize({width,height:width===640?450:width===375?812:900})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
 if(process.env.SHOTS)for(const colorScheme of ['light','dark']){
  await page.emulateMedia({colorScheme})
  await page.screenshot({path:path.join(process.env.SHOTS,'results'+width+(colorScheme==='dark'?'-dark':'')+'.png'),fullPage:true})
 }
}
await page.emulateMedia({colorScheme:'light'})
await page.setViewportSize({width:1280,height:900})
await page.evaluate(data=>{state.last_result=data;metrics()},savedResult)
await setShadow(undefined)
await click('#continueRound')
await page.waitForSelector('#roundWait:visible')
assert.match(await text('#roundCount'),/0 из 1$/)
await nav('stream');await click('#stream a[href="#collection"]')
await click('#limitsBox summary')
const clipLimit=page.locator('[name="video_seconds"]')
assert.equal(await clipLimit.inputValue(),'300')
await clipLimit.fill('301')
assert(await clipLimit.evaluate(e=>e.validity.rangeOverflow))
await clipLimit.fill('300')
const seconds=page.locator('[name="preview_seconds"]')
assert.equal(await seconds.inputValue(),'20')
await seconds.fill('61')
assert.equal(await seconds.evaluate(e=>e.validity.rangeOverflow),true)
await seconds.fill('35')
await page.fill('[name="round_posts"]','50')
await click('#limitForm button[type="submit"]')
await page.waitForFunction(()=>!document.getElementById('limitsBox').open)
await nav('round')
await page.waitForFunction(()=>document.querySelector('#roundInfo').textContent.includes('Раунд 2'))
assert.equal(await page.evaluate(async()=>(await request('pipeline')).limits.preview_seconds),35)
assert.match(await text('#roundCount'),/0 из 50/)
await page.waitForSelector('#roundWait:visible')
assert.match(await text('#previousTitle'),/Итоги раунда 1/)
assert.equal(await text('#prevYes'),'3')
assert.equal(await text('#prevNo'),'1')
const waitUrl='**/api/state?scope=round'
const sampleWait=await page.evaluate(()=>({
 round:state.round,round_limit:50,reviewed:0,panel:[],total:100,current:null,
 waiting:{...state.waiting,mode:'running',online:true,reported:true,sources:33,models:7,trained:2,report_time:Math.floor(Date.now()/1000),
  labels:50,queued:50,scored:13,reasons:['cpu'],delayed:19,
  previous:{round:1,posts:50,yes:18,no:52,skip:0}}
}))
const parallelState={...sampleWait,progress:{done:309,total:350,prepared:0,ahead:81,target:150},
 panel:['a','b','c','d','e','f','g'],reviewed:50,waiting:{...sampleWait.waiting,reasons:[],delayed:0,blocked:'',queued:0}}
await page.evaluate(x=>{Object.assign(state,x);round()},parallelState)
assert(await page.evaluate(()=>waitingHere()))
assert.match(await text('#prepTitle'),/Завершаем/)
assert.equal(await text('#forecastCount'),'309 из 350')
assert.equal(await text('#queueCount'),'81 из 150')
if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'finishing.png')})
// A last-vote response can arrive without progress (e.g. during a rolling update).
await page.evaluate(x=>{applyRound(x);round()},{...parallelState,waiting:null,progress:null})
assert(await page.evaluate(()=>waitingHere()))
assert(await page.locator('#roundWait').isVisible())
assert(await page.locator('#emptyRound').isHidden())
assert(await page.locator('#forecastBar').isVisible())
assert.equal(await page.locator('#forecastBar').getAttribute('value'),null)
await page.route(waitUrl,r=>r.fulfill({json:parallelState}),{times:1})
await click('#prepRetry')
await page.waitForFunction(()=>document.getElementById('forecastCount').textContent==='309 из 350')
assert.match(await text('#prepNote'),/41/)
const trainingState={...sampleWait,progress:{...parallelState.progress,prepared:50,done:0,total:0},
 waiting:{...parallelState.waiting,queued:50,fits:['clip-cpu','dino-cpu','dino-cuda','siglip-cuda','clip-motion','siglip-motion','siglip-av'].map((name,i)=>({name,done:i<2}))}}
await page.evaluate(x=>{Object.assign(state,x);round()},trainingState)
assert.match(await text('#prepTitle'),/Дообучаем/)
assert.equal(await page.locator('#fitList .fitted').count(),2)
assert.equal(await text('#modelCount'),'2 из 7')
for(const width of [375,1280]){
 await page.setViewportSize({width,height:850})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
 if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'fitting'+width+'.png')})
}
await page.evaluate(x=>{Object.assign(state,x,{progress:null});round()},sampleWait)
let waitHits=0
await page.route(waitUrl,async route=>{
 waitHits++
 await route.fulfill({json:sampleWait})
})
await click('#prepRetry')
await page.waitForFunction(()=>document.querySelector('#modelCount').textContent==='2 из 7')
assert.equal(await text('#forecastCount'),'13 из 50')
assert.equal(await text('#queueCount'),'50 из 50')
assert(await page.locator('#closeRound').isHidden())
assert.match(await text('#prepReason'),/CPU/)
assert.match(await text('#prepReason'),/19/)
for(const width of [320,375,640,768,1280,1920]){
 await page.setViewportSize({width,height:width===640?450:width===375?812:900})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),width+' waiting')
 if(process.env.SHOTS){
  for(const colorScheme of ['light','dark']){
   await page.emulateMedia({colorScheme})
   await page.screenshot({path:path.join(process.env.SHOTS,'waiting'+width+(colorScheme==='dark'?'-dark':'')+'.png'),fullPage:true})
  }
 }
}
await page.emulateMedia({colorScheme:'light'})
await page.setViewportSize({width:1280,height:900})
await page.route(waitUrl,route=>route.fulfill({status:503}),{times:1})
await click('#prepRetry')
await page.waitForSelector('#prepError:visible')
assert.equal(await text('#modelCount'),'2 из 7')
sampleWait.waiting.online=false
await click('#prepRetry')
await page.waitForFunction(()=>document.querySelector('#prepTitle').textContent.includes('подключения ПК'))
assert.doesNotMatch(await text('#prepReason'),/CPU/)
assert(await page.locator('#prepError').isHidden())
await click('#prepDetails')
await page.waitForSelector('#collection:visible')
await nav('round')
await click('#previousRound a')
await page.waitForSelector('#quality:visible')
await nav('round')
const readyItem=await page.evaluate(()=>state.current)
assert.equal(readyItem,null)
const automatic={...sampleWait,panel:['fixture-cpu'],current:waitingFixture}
await page.route(waitUrl,route=>route.fulfill({json:automatic}),{times:1})
await page.waitForSelector('#grid [data-vote="1"]:enabled',{timeout:12000})
assert(await page.locator('#roundWait').isHidden())
await click('#fast')
const beforeDraft=waitHits
await vote(1)
await page.evaluate(()=>pollRound())
assert.equal(waitHits,beforeDraft)
assert.equal(await page.locator('#grid [aria-pressed=true]').innerText(),'Да')
await page.unroute(waitUrl)
await click('#reload')
await page.waitForSelector('#roundWait:visible')
await nav('quality');assert.match(await text('#scores'),/fixture-cpu/)
// A channel may contain two different animated documents with the same fallback.
const customIds=['custom:8100000000000000001','custom:8100000000000000002']
const image='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
const icons=[{id:'🔥'},...customIds.map((id,n)=>({id,number:n+1,alt:'🔥',image})),{id:'👍'},{id:'❤️'},{id:'✨'}]
const unsafe='<img src=x onerror=alert(1)>'
const windowStats={
 n:10,manual:6,confirmed:4,legacy:2,unpredicted:1,top1:71.4,top1_n:7,top3:75,top3_n:8,
 exact:50,unchanged:40,second:33.3,second_n:3,custom:{n:2,exact:50},
 icons:{[customIds[1]]:{predicted:2,selected:3,kept:1},[unsafe]:{predicted:0,selected:1,kept:0}},
 matrix:{'':{[customIds[1]]:1},'🔥':{'':3,[unsafe]:1}}
}
const emptyStats={n:0,manual:0,confirmed:0,legacy:0,unpredicted:0,top1:null,top3:null,top3_n:0,
 exact:null,unchanged:null,second:null,second_n:0,custom:{n:0,exact:null},icons:{},matrix:{}}
const profiles={
 version:'demo',Hybrid:{train:20,n:4,top1:50,top3:75,exact:25,second:null,recall:50,macro:40,coverage:100,
  custom_n:2,custom_exact:50,decay_days:30,validation:{0:{n:3,exact:0,top3:33.3},30:{n:3,exact:33.3,top3:66.7}}},
 [unsafe]:{train:3,n:0}
}
const previousPublication=await page.evaluate(data=>{
 const previous=state.publication
 state.publication={...previous,...data}
 publication()
 return previous
},{icons,feedback:{'25':emptyStats,'50':windowStats,'100':windowStats,all:windowStats},report:profiles})
assert.equal(await text('#feedbackWindow [aria-pressed=true]'),'50')
assert.match(await text('#feedbackTotal'),/Решений · 13 .*С прогнозом · 10 .*без прогноза · 1 .*источник · 2/)
assert.deepEqual(await page.locator('#feedbackRates span').allTextContents(),
 ['71.4% · решений 7','75% · решений 8','50% · решений 10','40% · решений 10','33.3% · решений 3','50% · решений 2'])
await click('#feedbackIcons summary')
await click('#feedbackMatrix summary')
await click('#reactionReport summary')
assert.match(await text('#feedbackIcons'),/🔥 №2\s+Предложено · 2 \/ Выбрано · 3\s+Сохранено · 1/)
assert.match(await text('#reactionReport'),/В тройке · 75%.*30 дней · Выбран.*66.7%/s)
assert.equal(await page.locator('#feedback img,#reactionReport img').count(),0)
assert((await text('#feedbackMatrix')).includes(unsafe))
for(const width of [320,375,768,1280]){
 await page.setViewportSize({width,height:830})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
 assert.equal(await page.locator('#feedbackMatrix table').isVisible(),width>730)
 assert.match(await text('#feedbackMatrix'),/Без реакции/)
 if(width<730)assert.match(await text('#feedbackMatrix'),/Без реакции → 🔥 №2 · 1/)
}
for(const period of ['25','100','all','50']){
 await click('#feedbackWindow [data-window="'+period+'"]')
 assert.match(await text('#feedbackTotal'),period==='25'?/Решений · 0/:/Решений · 13/)
 if(period==='25')assert.match(await text('#feedbackRates'),/— · решений 0/)
}
await page.evaluate(data=>{state.publication=data;publication()},previousPublication)
assert.equal(await page.locator('#feedback').isVisible(),Boolean(previousPublication.feedback))
await page.route('**/api/refresh-reactions',r=>r.fulfill({json:{
 palette:{version:'demo',custom:2,manual:customIds,stamp:1771111111},maximum:3,icons
}}))
await nav('batch')
await page.waitForFunction(()=>document.querySelector('#paletteTitle').textContent.includes('Особых 2'))
await click('#reactionPalette summary')
assert.match(await text('#paletteHint'),/до трёх реакций.*№1, №2/)
await click('#previewBtn');await page.waitForSelector('.entry')
assert.match(await text('#preview'),/1, 3, 4/);assert(await page.locator('#release').isDisabled())
const parts=['Серия A','Серия B','Отдельные'].map((series,i)=>({
 post:'one',series,items:[{...waitingFixture.items[0],pos:i+1}],ref:'test-'+i,
 choice:{origin:'model',rev:1,icons:['🔥']}
}))
parts[0].choice.top3=[customIds[1],'gone',customIds[1],'🔥',customIds[0]]
parts[1].choice={origin:'manual',rev:2,icons:['❤️'],top3:['👍']}
await page.route('**/api/preview',r=>r.fulfill({json:{rows:parts,tag:'demo'}}),{times:1})
await click('#previewBtn')
await page.waitForFunction(()=>document.querySelectorAll('#preview .entry').length===3)
assert.match(await text('#count'),/Исходных постов · 1 .*Предложений · 3/)
assert.match(await text('#preview'),/Серия A · Позиции 1/)
assert.match(await text('#preview'),/Серия B · Позиции 2/)
assert.match(await text('#preview'),/Отдельные · Позиции 3/)
assert(await page.locator('#release').isDisabled())
const paletteButtons=page.locator('.entry .iconChoices').first()
await paletteButtons.getByText('Заменить').click()
const special=paletteButtons.getByRole('button',{name:'Особая реакция №2 · 🔥'})
assert.equal(await page.locator('#paletteSwatches [role=img]').count(),icons.length)
assert.equal(await paletteButtons.locator('.reactionLabel').innerText(),'Рекомендуем')
assert.deepEqual(await paletteButtons.locator('[aria-pressed]').evaluateAll(bs=>bs.map(b=>b.title)),
 ['Особая реакция №2 · 🔥','🔥','Особая реакция №1 · 🔥','👍','❤️','✨'])
assert(await special.evaluate(b=>document.activeElement===b))
await page.keyboard.press('Space')
assert.equal(await special.getAttribute('aria-pressed'),'true')
await page.keyboard.press('Escape')
assert.equal(await paletteButtons.locator('[aria-expanded=false]').evaluate(b=>document.activeElement===b),true)
assert.equal(await paletteButtons.locator('[aria-pressed=true]').count(),1)
await page.keyboard.press('Enter')
assert.equal(await special.getAttribute('aria-pressed'),'false')
await special.click()
assert.equal(await special.getAttribute('aria-pressed'),'true')
assert.equal(await paletteButtons.getByRole('button',{name:'Особая реакция №1 · 🔥'}).getAttribute('aria-pressed'),'false')
if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'series.png')})
for(const width of [320,375,768,1280]){
 await page.setViewportSize({width,height:830})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
 assert(await paletteButtons.locator('.reactionGrid').evaluateAll(groups=>groups.every(g=>{
  const sizes=Array.from(g.children,b=>b.getBoundingClientRect())
  return sizes.every(r=>r.height>=46&&r.width>=46)&&
   (innerWidth>375||sizes.every(r=>Math.abs(r.width-sizes[0].width)<1&&r.y===sizes[0].y))
 })))
 assert(await special.locator('img').evaluate(img=>img.width===30&&img.height===30))
 if(process.env.SHOTS)await page.locator('#batch').screenshot({path:path.join(process.env.SHOTS,'icons'+width+'.png')})
}
let chosen
await page.route('**/api/choose-reaction',async r=>{
 chosen=r.request().postDataJSON()
 await r.fulfill({json:{origin:'manual',rev:2,icons:chosen.icons}})
})
await paletteButtons.getByText('Подтвердить').click()
await page.waitForFunction(()=>document.querySelector('.entry .iconChoices')?.innerText.includes('Ваш выбор'))
assert.deepEqual(chosen.icons,['🔥',customIds[1]])
assert(await page.locator('#release').isDisabled())
const editors=page.locator('.entry .iconChoices')
await editors.nth(1).getByText('Заменить').click()
assert.equal(await editors.nth(1).locator('.reactionGrid').first().locator('button').count(),1)
assert.equal(await editors.nth(1).locator('[aria-pressed=true]').getAttribute('title'),'❤️')
await page.keyboard.press('Escape')
await editors.nth(2).getByText('Заменить').click()
assert.equal(await editors.nth(2).locator('.reactionLabel').count(),0)
assert.equal(await editors.nth(2).locator('[aria-pressed]').count(),icons.length)
for(const icon of ['👍','❤️','✨'])await editors.nth(2).getByTitle(icon,{exact:true}).click()
assert.equal(await editors.nth(2).locator('[aria-pressed=true]').count(),3)
await editors.nth(2).getByText('Подтвердить').click()
await page.waitForFunction(()=>document.querySelectorAll('.entry .iconChoices')[2]?.innerText.includes('Ваш выбор'))
assert.deepEqual(chosen.icons,['🔥','👍','❤️'])
await page.keyboard.press('Escape')
const mockFeedback=async (next,hold,received)=>page.route('**/api/state',async r=>{
 received?.(r.request())
 const data=await (await r.fetch()).json()
 const feedback={'25':next,'50':next,'100':next,all:next}
 if(hold)await hold
 await r.fulfill({json:{...data,publication:{...data.publication,feedback}}})
},{times:1})
await mockFeedback(windowStats)
await nav('quality')
await page.waitForFunction(()=>document.querySelector('#feedbackTotal').textContent.includes('Решений · 13'))
await nav('batch')
await page.waitForFunction(()=>document.querySelector('#paletteTitle').textContent.includes('Особых 2'))
await page.unroute('**/api/refresh-reactions')
await page.route('**/api/preview',r=>r.fulfill({json:{rows:parts,tag:'demo'}}),{times:1})
await click('#previewBtn')
await page.waitForSelector('.entry .iconChoices')
const holdChoice=async index=>{
 let release,received
 const delayed=new Promise(resolve=>{release=resolve})
 const sent=new Promise(resolve=>{received=resolve})
 await page.route('**/api/choose-reaction',async r=>{
  received()
  await delayed
  await r.fulfill({json:{origin:'manual',rev:3,icons:[]}})
 },{times:1})
 await editors.nth(index).getByText('Без реакции').click()
 await sent
 return release
}
const releaseChoice=await holdChoice(2)
const releaseOther=await holdChoice(1)
await nav('quality')
assert.match(await text('#feedbackTotal'),/Решений · 13/)
let releaseOlder,receivedOlder
const older=new Promise(resolve=>{releaseOlder=resolve})
const requested=new Promise(resolve=>{receivedOlder=resolve})
await mockFeedback({...windowStats,n:11,manual:7,top1_n:8,top1:75},older,receivedOlder)
releaseChoice()
const earlier=await requested
await mockFeedback({...windowStats,n:12,manual:8,top1_n:9,top1:77.8})
releaseOther()
await page.waitForFunction(()=>document.querySelector('#feedbackTotal').textContent.includes('Решений · 15'))
releaseOlder()
await earlier.response()
await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))))
assert.match(await text('#feedbackTotal'),/Решений · 15/)
assert.equal(await page.locator('#feedbackRates span').first().innerText(),'77.8% · решений 9')
assert.equal(await page.evaluate(()=>feedbackChanged),false)
await page.unroute('**/api/state')

assert.deepEqual(errors,[])
await nav('stream')
assert.equal(await page.locator('#mode option[value=shadow]').count(),1)
await page.locator('#mode').selectOption('shadow')
assert(await page.locator('#shadowSettings').isVisible())
assert.match(await text('#shadowSettings'),/Resend.*ваши лайки.*скрыты до закрытия/)
assert(await page.locator('#thresholdLine').isHidden())
const settings=[]
await page.route('**/api/settings',r=>{
 settings.push(r.request().postDataJSON())
 return r.fulfill({json:{ok:true}})
})
await page.route('**/api/state',async r=>{
 const data=await (await r.fetch()).json()
 const saved=settings.at(-1)
 const config={shadow:true,...(saved.cuts?{video:saved.cuts.video,cuts:{...limits,top20:saved.cuts.top20}}:{})}
 const mode=['auto','hybrid'].includes(saved.mode)?'auto':'review'
 const automation={...data.automation,...saved.automation,hybrid:saved.mode==='hybrid'}
 await r.fulfill({json:{...data,mode,automation,selection:{...shadow,config},
  active_learning:saved.active_learning??data.active_learning,progress:parallelState.progress}})
})
const saveShadow=async(mode='shadow')=>{
 const count=settings.length
 await click('#settings')
 await page.waitForFunction(expected=>document.querySelector('#mode').value===expected&&
  document.querySelector('#status').textContent==='Настройки сохранены'&&!document.querySelector('#settings').disabled,mode)
 assert.equal(settings.length,count+1)
}
await saveShadow()
assert.equal(settings[0].mode,'shadow')
assert.equal(settings[0].cuts,undefined)
const topCut=page.locator('#shadowCuts [name=top20]')
await topCut.fill('101')
await click('#settings')
assert.equal(settings.length,1)
await topCut.fill('42')
await saveShadow()
assert.deepEqual(settings[1].cuts,{...cuts,top20:42})
assert.equal(await topCut.inputValue(),'42')
await saveShadow()
assert.equal(settings[2].cuts,undefined)
assert.equal(settings[2].active_learning,undefined)
await page.check('#activeLearning')
await saveShadow()
assert.equal(settings[3].active_learning,true)
await saveShadow()
assert.equal(settings[4].active_learning,undefined)
await page.locator('#mode').selectOption('auto')
await page.fill('#miniSize','9')
await click('#settings')
assert.equal(settings.length,5)
await page.fill('#miniSize','10')
await page.fill('#videoThreshold','101')
await click('#settings')
assert.equal(settings.length,5)
await page.fill('#videoThreshold','80')
await page.check('#diverseSources')
await saveShadow('auto')
assert.deepEqual(settings[5].automation,{video:80,mini:10,diverse:true})
assert.equal(settings[5].active_learning,undefined)
await page.locator('#mode').selectOption('hybrid')
assert(await page.locator('#videoThreshold').isDisabled())
assert.match(await text('#autoHint'),/видео и GIF.*ручную сверку/)
await saveShadow('hybrid')
assert.equal(settings[6].mode,'hybrid')
assert.deepEqual(settings[6].automation,{video:80,mini:10,diverse:true})
assert.equal(settings[6].cuts,undefined)
await page.evaluate(()=>{
 state.automation.previous={model:'fixture-cpu',threshold:44,video:77,mini:20,hybrid:false,diverse:false}
 stream()
})
await click('#restorePolicy')
assert.equal(await page.inputValue('#mode'),'auto')
assert.equal(await page.inputValue('#model'),'fixture-cpu')
assert.equal(await page.inputValue('#autoThreshold'),'44')
assert.equal(await page.inputValue('#videoThreshold'),'77')
assert.equal(await page.inputValue('#miniSize'),'20')
assert.equal(await page.isChecked('#diverseSources'),false)
assert.equal(settings.length,7)
for(const width of [320,375,768,1280]){
 await page.setViewportSize({width,height:840})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
}
await page.unroute('**/api/settings')
await page.unroute('**/api/state')
await page.route('**/api/state',async r=>{
 const data=await (await r.fetch()).json()
 delete data.selection
 delete data.automation
 delete data.quality
 delete data.active_learning
 await r.fulfill({json:data})
},{times:1})
await page.reload()
await page.waitForSelector('#mode:visible')
assert.equal(await page.locator('#mode option[value=shadow]').count(),0)
assert.equal(await page.locator('#mode option[value=hybrid]').count(),0)
assert(await page.locator('#automationSettings').isHidden())
assert(await page.locator('#qualityOverview').isHidden())
assert(await page.locator('#activeSettings').isHidden())
assert(await page.locator('#shadowSettings').isHidden())
await page.locator('#mode').selectOption('auto')
assert(await page.locator('#thresholdLine').isVisible())
await page.locator('#mode').selectOption('closed')
assert(await page.locator('#thresholdLine').isHidden())
assert.equal(await page.locator('#pub-start,#pub-end,#pub-interval').count(),0)
await page.check('#pub-scheduled')
await page.fill('#pub-daily','20')
assert.match(await text('#timing'),/72 мин/)
await page.fill('#pub-daily','15')
assert.match(await text('#timing'),/96 мин/)
await page.check('#pub-adaptive')
assert(await page.locator('#pub-daily').isHidden())
assert(await page.locator('#pub-stock').isHidden())
assert.match(await text('#paceSummary'),/15 постов.*Resend 15/)
assert.match(await text('#paceInfo'),/максимум 20/)
await page.uncheck('#pub-adaptive')
assert(await page.locator('#paceDetails').isHidden())
await page.check('#pub-adaptive')
await click('#settings')
await page.waitForFunction(()=>document.body.innerText.includes('Настройки сохранены'))
await page.reload()
await page.waitForSelector('#paceDetails:visible')
assert(await page.isChecked('#pub-adaptive'))
assert(await page.locator('#paceDetails').isVisible())
assert.match(await text('#timing'),/96 мин/)
await nav('batch')
await click('#shelves button:nth-child(3)')
await page.waitForFunction(()=>document.querySelector('#count').textContent.includes('пока нет'))
await nav('stream')
await click('#stream a[href="#training"]')
await page.waitForSelector('#trainingTab[aria-pressed=true]')
assert.match(await text('#selectedCount'),/0$/)
await page.waitForFunction(()=>document.querySelector('.av img')?.src.startsWith('blob:'))
assert(await page.locator('#startTools').isHidden())
assert.equal(await page.inputValue('#since'),'2026-07-16')
await page.getByRole('button',{name:/Архив/}).click()
assert.equal(await page.locator('.tile').count(),1)
await page.fill('#query','@studio')
await page.locator('.tile').click()
await click('[data-check="1"]')
assert.match(await text('#selectedCount'),/3$/)
await page.fill('#since','2026-07-20')
assert.equal(await page.inputValue('[data-day="2"]'),'2026-07-16')
await click('#applyDay')
await page.fill('[data-day="2"]','2026-08-01')
await click('#apply');await page.waitForSelector('#note:not(:empty)')
await page.reload();await page.waitForSelector('#trainingTab[aria-pressed=true]')
assert.match(await text('#selectedCount'),/3$/)
assert.equal(await page.inputValue('[data-day="2"]'),'2026-08-01')
assert.equal(await page.inputValue('[data-day="1"]'),'2026-07-20')
await page.fill('[data-day="1"]','2026-07-21')
assert(await page.isEnabled('#apply'))
await click('#undo')
assert.equal(await page.inputValue('[data-day="1"]'),'2026-07-20')
for(let width of [320,375,768,1280]){
 await page.setViewportSize({width,height:900})
 await page.locator('[data-day="2"]').scrollIntoViewIfNeeded()
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'training '+width)
 if(process.env.SHOTS&&[375,1280].includes(width))await page.screenshot({path:path.join(process.env.SHOTS,'training'+width+'.png')})
}
await nav('stream')
assert.match(await text('#history'),/Разные даты/)
assert.match(await text('#trainingState'),/01\.08\.2026/)
await nav('sources')
await click('#externalTab')
await page.waitForSelector('#externalTab[aria-pressed=true]')
assert.match(await text('#selectedCount'),/4$/)
assert.deepEqual(errors,[])
await nav('stream')
await click('#stream a[href="#collection"]')
await page.waitForSelector('#runState:not(:empty)')
await click('#scan')
await page.waitForFunction(()=>document.getElementById('runState').textContent==='Инвентаризация')
await click('#runFlow')
await page.waitForFunction(()=>document.getElementById('runState').textContent==='Сбор включён')
await click('#pauseFlow')
await click('#limitsBox summary')
assert.equal(await page.locator('#limitForm [name$="_mbps"]').count(),0)
await page.fill('[name="target"]','3')
await click('#limitForm button')
await page.waitForFunction(()=>!document.getElementById('limitsBox').open)
await page.route('**/api/pipeline',async route=>{
 const response=await route.fetch(), f=await response.json()
 f.inventory=9;f.unique=9;f.snapshot=true
 f.rows=[{history:1,stage:'completed',kind:'photo',n:1,bytes:1e6},{history:1,stage:'verified',kind:'video',n:8,bytes:5e8}]
 f.online=true;f.mode='running';f.delayed=8;f.last_completed=f.as_of-4230
 f.pc={phase:'clip-cpu',used:0,free:1e11,recipes:[],versions:[],models:{},hub:{
   managed:14,total:14,pending:[],ram_free:0,reserve:16384
 },waits:{'motion-gpu':{reason:'ram',ram:6144,retry:f.as_of+30,since:f.as_of-127}}}
 await route.fulfill({response,json:f})
})
await page.evaluate(()=>readFlow())
await page.waitForSelector('#waitInfo:visible')
assert.match(await text('#steps'),/1 из 9/)
assert.match(await text('#waitStatus'),/оперативной памяти.*8 вложений/)
assert.match(await text('#lastDone'),/1 ч 10 мин/)
await page.focus('#waitInfo summary')
await page.keyboard.press('Enter')
assert.match(await text('#waitRows'),/motion-gpu.*6 ГиБ/s)
assert.match(await text('#waitRows'),/Свободно 0 ГиБ/)
await page.evaluate(()=>readFlow())
assert(await page.locator('#waitInfo').evaluate(el=>el.open))
await page.evaluate(()=>{
 const f=lastFlow
 renderFlow({...f,issues:[{post:'example',id:55,slot:1,issue:'fetch:Изменился состав альбома <test>',size:120,tries:2,stage:'retry'}]})
 const problems=document.querySelector('#problems')
 if(!problems.textContent.includes('Загрузка из Telegram · Изменился состав альбома <test>')||
    problems.querySelector('test')||!problems.querySelector('button[data-retry="55"]'))throw Error('fetch reason')
 renderFlow({...f,online:false})
 if(!document.querySelector('#waitInfo').hidden||document.querySelector('#waitStatus').textContent)throw Error('stale wait')
 renderFlow({...f,mode:'paused'})
 if(!document.querySelector('#waitInfo').hidden)throw Error('paused')
 renderFlow({...f,pc:{...f.pc,hub:{reason:'Игровой режим'},waits:{}}})
 if(!document.querySelector('#waitStatus').textContent.includes('Игровой'))throw Error('game')
 renderFlow({...f,pc:{...f.pc,hub:{managed:8,total:14,pending:['clip-cpu']},waits:{}}})
 if(!document.querySelector('#waitRows').textContent.includes('8 из 14'))throw Error('permissions')
 renderFlow(f)
})
for(let section of ['collection','dataset']){
 if(section==='dataset')await click('#collection a[href="#dataset"]')
 await page.waitForSelector('#'+section+':visible')
 for(const width of [320,375,768,1280,1920]){
  await page.setViewportSize({width,height:900})
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),section+' '+width)
  if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,section+width+'.png'),fullPage:true})
 }
}
const shortRound={...parallelState,reviewed:7,active_learning:true,
 progress:{...parallelState.progress,active:true,pool:3,pool_ready:0,can_shrink:true}}
await nav('round')
await page.evaluate(x=>{applyRound(x);round()},shortRound)
assert.match(await text('#roundStats'),/Готово кандидатов 0 из 3/)
assert(await page.locator('#shrink').isVisible())
const partialAudit={...shortRound,round_limit:15,active_learning:false,progress:{audit:true,can_shrink:true}}
await page.evaluate(x=>{applyRound(x);round();resultProgress()},partialAudit)
assert.match(await text('#prepTitle'),/Мини-сверка/)
assert.doesNotMatch(await text('#round'),/undefined|NaN/)
for(const id of ['roundStats','forecastBar','modelMeter','nextFit'])assert(await page.locator('#'+id).isHidden())
assert(await page.locator('#shrink').isVisible())
let shrinks=0
await page.route('**/api/shrink',r=>{
 assert.deepEqual(r.request().postDataJSON(),{round:shortRound.round})
 shrinks++
 return shrinks===1?r.fulfill({status:409,body:'Сверка изменилась'}):r.fulfill({json:{ok:true}})
})
await page.evaluate(()=>{window.confirm=()=>false})
await click('#shrink')
assert.equal(shrinks,0)
await page.evaluate(()=>{window.confirm=()=>true})
await click('#shrink')
await page.waitForFunction(()=>document.querySelector('#alert').textContent==='Сверка изменилась')
assert(await page.locator('#shrink').isVisible())
const audit={round:shortRound.round,checked:4,videos:3,misses:[{id:unsafePost,positions:[2,4]}],
 policy:{hybrid:true,model:'fixture-cpu',threshold:44,video:77}}
const quality={sources:[{source:unsafePost,posts:10,useful:3,useful_pct:30,contribution_pct:100,approved:1,rejected:1,approval_pct:50}],
 diversity:{sources:1,useful_sources:1,top_share_pct:100,effective_sources:1},
 drift:[{family:'DINO',recent:{rounds:[6,7,8,9,10],hits:44,likes:50,recall_pct:88},
  previous:{rounds:[1,2,3,4,5],hits:48,likes:50,recall_pct:96},delta_pp:-8,warning:true}],
 compute:{reported_at:1771111111,fresh:false,encoders:{DINO:25},
  models:[{family:'DINO',version:'fixture-cpu',forecasts:10,items:25,compute_ms:null}]}}
await page.route('**/api/state',async r=>{
 const data=await (await r.fetch()).json()
 const last_result={metrics:{},summary:{round:shortRound.round,posts:7,yes:2,no:5,skip:0,sample:'audit'}}
 await r.fulfill({json:{...data,round:shortRound.round+1,quality,last_result,automation:{...data.automation,audit}}})
},{times:1})
await click('#shrink')
await page.waitForSelector('#quality:visible')
assert.equal(shrinks,2)
for(const [sample,label] of [['audit','Мини-сверка'],['active','Активный выбор'],['dependent','Повторная выборка']]){
 if(sample!=='audit')await page.evaluate(s=>{state.last_result.summary.sample=s;metrics()},sample)
 assert((await text('#resultVotes')).includes(label))
 assert.match(await text('#resultVotes'),/не входит в независимые метрики/)
 assert.match(await text('#scores'),/Все раунды/)
}
await page.selectOption('#resultScope','all')
assert(await page.locator('#resultVotes').isHidden())
await page.selectOption('#resultScope','last')
assert.match(await text('#auditSummary'),/Проверено пропусков 4 .*вручную 3/)
await click('#auditMisses summary')
assert((await text('#auditMisses')).includes(unsafePost+' · позиции 2, 4'))
for(const id of ['sourceReport','driftReport','computeReport'])await click('#'+id+' summary')
assert.match(await text('#sourceReport'),/С лайками · 3 из 10 .*Доля одобрений · 50%/s)
assert.match(await text('#driftReport'),/Снижение · -8 п. п.*44 из 50.*48 из 50/s)
assert.match(await text('#computeReport'),/Отчёт устарел.*Векторов · 25.*Время вычислений неизвестно/s)
assert.equal(await page.locator('#auditReport img,#qualityOverview img').count(),0)
for(const width of [320,375,768,1280]){
 await page.setViewportSize({width,height:840})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
}
assert.deepEqual(errors,[])
console.log('Chrome OK: auto-finish, results, next round, waiting, automatic reveal, quick votes, touch, drag, cancel, autoplay, fallback, seek, fullscreen, album, swipe, mixed media, retry, solo, pipeline, dataset, QR, archive, training, external sources, reload, layouts, review, scores, batch gate, shadow, active, hybrid, mini-review, quality')
}finally{if(b)await b.close();service.kill()}
})().catch(e=>{console.error(e);process.exitCode=1})
