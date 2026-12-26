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
await page.goto('http://127.0.0.1:'+port)
await page.fill('#key','U'.repeat(36));await click('#login button')
await page.waitForSelector('.tile')
await page.route('**/api/avatar/0/12345',async route=>{
 assert.equal(route.request().headers().authorization,'Bearer '+'U'.repeat(36))
 await route.fulfill({contentType:'image/png',body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=','base64')})
})
assert(await page.locator('#dateTools').isHidden())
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
await click('#apply');await page.waitForSelector('#note:not(:empty)')
await page.reload();await page.waitForSelector('.tile')
assert.match(await text('#selectedCount'),/4$/)
for (let width of [320,375,768,1280,1920]){
 await page.setViewportSize({width,height:900})
 for(let id of ['sources','round','quality','batch','review','stream']){
 await nav(id)
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),width+' '+id)
 if(process.env.SHOTS&&['sources','round'].includes(id)&&[375,1280].includes(width))await page.screenshot({path:path.join(process.env.SHOTS,id+width+'.png')})
 }}
await nav('round')
const vote=value=>click('#grid [data-vote="'+value+'"]')
const frame=n=>click('#frames button:nth-child('+n+')')
const series=x=>page.selectOption('#series',x)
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
await vote(1);await series('A');await click('#next');await vote(-1);await series('B')
await frame(3);await vote(0);await series('C')
for(const width of [320,375,768,1280,1920]){
 await page.setViewportSize({width,height:width===375?812:900})
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),width+' album')
 assert.equal(await page.locator('#frames button:visible').count(),10)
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
assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
if(process.env.SHOTS)await page.screenshot({path:path.join(process.env.SHOTS,'album200.png'),fullPage:true})
await page.setViewportSize({width:1280,height:900})
await click('#allDifferent')
assert.equal(await page.inputValue('#series'),'-')
assert.equal(await page.locator('#frames button[aria-label*="Отдельно"]').count(),10)
await click('#allDifferent')
assert.equal(await page.inputValue('#series'),'C')
await click('#allDifferent');await series('A')
await frame(1);await series('A')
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
await page.locator('#viewer video:visible').evaluate(async v=>{v.muted=true;v.loop=true;await v.play()})
await vote(0);await click('#next')
assert(await page.locator('#viewer video').first().evaluate(v=>v.paused))
await click('#viewer button:has-text("Повторить")')
await page.waitForFunction(()=>document.querySelector('#viewer > div:not([hidden]) video')?.readyState>=1)
await vote(-1);await click('#next');await vote(1)
await click('#save');await page.waitForFunction(()=>state.current?.id==='fixture')
assert.deepEqual(saved[2].votes,[1,0,-1,1])
assert.deepEqual(saved[2].groups,['A','A','-','?'])
await page.unroute('**/api/review')
await page.waitForSelector('.expand img:visible')
await click('#viewer .expand:visible');await page.waitForSelector('#zoom:visible');await page.keyboard.press('Escape')
await vote(1);await page.keyboard.press('ArrowRight');await vote(-1)
await click('#previous');assert.equal(await page.locator('#grid [aria-pressed=true]').innerText(),'Да')
await frame(3);await vote(1);await click('#next');await vote(1)
await click('#save');await page.waitForSelector('#save',{state:'hidden'})
page.on('dialog',d=>d.accept());await click('#closeRound');await page.waitForFunction(()=>document.querySelector('#roundInfo').textContent.includes('Раунд 2'))
await nav('quality');assert.match(await text('#scores'),/fixture-cpu/)
await nav('batch');await click('#previewBtn');await page.waitForSelector('.entry')
assert.match(await text('#preview'),/1, 3, 4/);assert(await page.locator('#release').isDisabled())
assert.deepEqual(errors,[])
await nav('stream')
await click('#stream a[href="#training"]')
await page.waitForSelector('#trainingTab[aria-pressed=true]')
assert.match(await text('#selectedCount'),/0$/)
await page.waitForFunction(()=>document.querySelector('.av img')?.src.startsWith('blob:'))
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
assert.deepEqual(errors,[])
console.log('Chrome OK: album, swipe, mixed media, retry, solo, pipeline, dataset, QR, archive, training, external sources, reload, layouts, review, scores, batch gate')
}finally{if(b)await b.close();service.kill()}
})().catch(e=>{console.error(e);process.exitCode=1})
