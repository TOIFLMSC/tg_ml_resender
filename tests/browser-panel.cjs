const {chromium} = require('playwright')
const {spawn} = require('node:child_process')
const {once} = require('node:events')
const {createInterface} = require('node:readline')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const origin='https://agent-test.toinex.com'
const full = process.argv.includes('--full')
const service = spawn(process.env.PYTHON || '.venv/Scripts/python.exe', ['-m','tests.panel_fixture', ...(full?['--compare']:[])], {
  stdio: ['pipe','pipe','inherit'], windowsHide:true
})
const saveTo = process.env.PANEL_SHOTS || '.local/shots'
fs.mkdirSync(saveTo,{recursive:true})
async function run(){
 const input=createInterface({input:service.stdout})
 const [line]=await Promise.race([once(input,'line'),once(service,'exit').then(()=>{throw Error('fixture')})])
 const [local,web,...codes]=line.split(' ')
 const browser=await chromium.launch({channel:'chrome'})
 try{
  for (const [device,viewport] of Object.entries({tablet:{width:820,height:1180},pc:{width:1440,height:960}})){
   const errors=[]
   const pages=[]
   for (const mode of ['local','web']){
    const page=await browser.newPage({viewport,hasTouch:device==='tablet',deviceScaleFactor:1})
    page.setDefaultTimeout(7500)
    page.on('pageerror',e=>{errors.push(e.message);console.error(e.message)})
    page.on('console',m=>{if(m.type()==='error'&&!m.text().includes('net::ERR_FAILED')) console.error(m.text().slice(0,160))})
    page.on('response',r=>{if(r.status()>=400) console.error(r.status(),new URL(r.url()).pathname)})
    pages.push(page)
    await page.route('**/*',async route=>{
     const req=route.request(),url=new URL(req.url())
     if(mode==='local')return url.origin==='http://127.0.0.1:'+local?route.continue():route.abort()
     if(url.origin!==origin)return route.abort()
     const headers={...await req.allHeaders(),host:url.host,'x-forwarded-host':url.host,
       'x-forwarded-proto':'https','x-forwarded-for':'192.0.2.1'}
     assert(!headers.authorization)
     const response=await route.fetch({url:'http://127.0.0.1:'+web+url.pathname+url.search,headers,maxRedirects:0})
     await route.fulfill({response})
    })
    if(mode==='local')await page.goto('http://127.0.0.1:'+local+'/#login='+'U'.repeat(36))
    else{
     await page.goto(origin)
     await page.locator('input[name=login]').fill('owner')
     await page.locator('input[name=password]').fill('example password')
     await page.click('#login .primary')
     await page.click('#alternative')
     await page.locator('input[name=code]').fill(codes.shift())
     await page.click('#login .primary')
     await page.locator('input[name=pin]').fill('123456')
     await page.click('#login .primary')
    }
    await page.waitForSelector('#shell:visible')
    if(mode==='web'){
     assert(!await page.evaluate(()=>sessionStorage.getItem('owner')))
     assert.equal(await page.locator('#key').count(),0)
     if(!full)assert(await page.isDisabled('#apply'))
     assert.equal(await page.isDisabled('#settings'),!full)
     assert.equal(await page.isVisible('#connect'),full)
    }
    assert.equal(await page.locator('nav a').count(),6)
    for(const section of ['sources','round','quality','batch','review','stream','collection','dataset']){
     await page.locator('a[href="#'+section+'"]:visible').first().click()
     await page.waitForSelector('#'+section+':visible')
     if(section==='round')await page.waitForSelector('#viewer [data-ready=true]')
     if(section==='batch')await page.click('#previewBtn')
     if(section==='collection'||section==='dataset')await page.waitForSelector('#fields input',{state:'attached'})
     if(mode==='web' && section==='collection'){
      for(const id of ['scan','runFlow'])assert.equal(await page.isDisabled('#'+id),!full)
      if(!full)for(const id of ['pauseFlow','trainNow'])assert(await page.isDisabled('#'+id))
     }
     await page.waitForTimeout(160)
     assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),section+' overflow '+mode)
     if(['sources','round','quality','batch','stream'].includes(section)){
      await page.screenshot({path:path.join(saveTo,device+'-'+section+'-'+mode+'.png'),animations:'disabled'})
     }
    }
    await page.click('nav a[href="#round"]')
    await page.waitForSelector('#viewer [data-ready=true]')
    if(mode==='web'){
     await page.click('#devices')
     await page.waitForSelector('#list div')
     await page.click('#deviceClose')
     await page.evaluate(()=>window.dispatchEvent(new Event('pagehide')))
     assert(!await page.isVisible('#shell'))
     await page.evaluate(()=>window.dispatchEvent(new Event('pageshow')))
     await page.waitForSelector('#shell:visible')
     await page.click('#lock')
     await page.waitForSelector('input[name=pin]')
     await page.fill('input[name=pin]','123456')
     await page.click('#login .primary')
     await page.waitForSelector('#shell:visible')
     await page.waitForSelector('#viewer [data-ready=true]')
     if(device==='pc'){
      await page.uncheck('#fast')
      for(const i of [1,2,3]){
       await page.click('#frames button:nth-child('+i+')')
       await page.click('#grid [data-vote="1"]')
      }
      const saved=page.waitForResponse(r=>r.url()===origin+'/api/review')
      await page.click('#save')
      assert.equal((await saved).status(),200)
     }
    }
    console.log(device,mode,'OK')
   }
   assert.deepEqual(errors,[])
   await Promise.all(pages.map(p=>p.close()))
  }
 }finally{await browser.close()}
}
run().catch(e=>{console.error(e.stack);process.exitCode=1}).finally(async()=>{
 if(service.exitCode!==null)return
 const done=once(service,'exit')
 service.stdin.end('\n')
 const timer=setTimeout(()=>service.kill(),4000)
 const [code]=await done
 if(code!==0) process.exitCode=1
 clearTimeout(timer)
})
