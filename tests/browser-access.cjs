const {chromium} = require('playwright')
const {spawn} = require('node:child_process')
const {once} = require('node:events')
const {createInterface} = require('node:readline')
const assert = require('node:assert/strict')

const host = 'agent-test.toinex.com'
const origin = 'https://' + host
const service = spawn(process.env.PYTHON || '.venv/Scripts/python.exe', ['-m', 'tests.web_fixture'], {
  stdio: ['pipe', 'pipe', 'inherit'], windowsHide: true
})

async function run() {
  const output = createInterface({input: service.stdout})
  let line
  try {
    ;[line] = await Promise.race([
      once(output, 'line'),
      once(service, 'exit').then(() => { throw Error('Fixture exited before reporting its port') })
    ])
  } finally {
    output.close()
  }
  const [port, recovery] = line.split(' ')
  const browser = await chromium.launch({channel: 'chrome'})
  try {
    const page = await browser.newPage()
    page.on('pageerror', error => console.error(error.message))
    page.setDefaultTimeout(8000)
    let failedWindow, lockStatus, pinRequests = 0, disconnect = false
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      if (url.pathname === '/api/login/pin') {
        pinRequests++
        if (disconnect) {
          disconnect = false
          return route.abort()
        }
      }
      const headers = {...await request.allHeaders(), host, 'x-forwarded-host': host,
        'x-forwarded-proto': 'https', 'x-forwarded-for': '192.0.2.1'}
      if (url.pathname === '/api/state' && !failedWindow) {
        failedWindow = headers['x-agent-window']
        return route.fulfill({status: 503})
      }
      const response = await route.fetch({url: 'http://127.0.0.1:' + port + url.pathname, headers})
      if (url.pathname === '/api/lock') lockStatus = response.status()
      await route.fulfill({response})
    })
    await page.goto(origin)
    const checkIcon = async () => {
      const link = page.locator('link[rel="icon"]')
      assert.equal(await link.getAttribute('href'), '/favicon.ico')
      // Chrome handles tab icons outside the fixture's page.route interception.
      const response = await page.request.get('http://127.0.0.1:' + port + '/favicon.ico', {
        headers: {host, 'x-forwarded-host': host, 'x-forwarded-proto': 'https', 'x-forwarded-for': '192.0.2.1'}
      })
      assert.equal(response.status(), 200)
      assert.equal(response.headers()['content-type'], 'image/x-icon')
      const bytes = await response.body()
      const size = await page.evaluate(async data => {
        const image = new Image()
        image.src = URL.createObjectURL(new Blob([new Uint8Array(data)], {type: 'image/x-icon'}))
        try {
          await image.decode()
          return image.naturalWidth
        } finally {
          URL.revokeObjectURL(image.src)
        }
      }, Array.from(bytes))
      assert.equal(size, 48)
      return bytes
    }
    const beforeLogin = await checkIcon()
    const fill = (name, value) => page.fill('input[name=' + name + ']', value)
    const unlock = async () => {
      const before = pinRequests
      await fill('pin', '123456')
      await page.waitForSelector('#shell:visible').catch(async error => {
        console.error('Login status:', await page.textContent('#message'))
        throw error
      })
      assert.equal(pinRequests, before + 1)
    }
    await fill('login', 'owner')
    await fill('password', 'example password')
    assert(!await page.isVisible('input[name=code]'))
    assert(!await page.isVisible('input[name=pin]'))
    await page.click('form .primary')
    await page.waitForSelector('input[name=code]')
    assert(!await page.isVisible('input[name=login]'))
    assert(!await page.isVisible('input[name=pin]'))
    assert.equal(await page.inputValue('input[name=password]'), '')
    await page.click('#alternative')
    await fill('code', recovery)
    await page.click('form .primary')
    await page.waitForSelector('input[name=pin]')
    assert(!await page.isVisible('input[name=code]'))
    assert.equal(await page.inputValue('input[name=code]'), '')
    assert.equal((await page.context().cookies(origin)).length, 0)
    const pin = page.locator('input[name=pin]')
    assert.equal(pinRequests, 0)
    await pin.fill('12345x')
    await pin.press('Enter')
    assert.equal(pinRequests, 0)
    await pin.clear()
    await pin.pressSequentially('12345')
    assert.equal(pinRequests, 0)
    await pin.press('Enter')
    assert.equal(pinRequests, 0)
    const locked = page.waitForResponse(r => r.url() === origin + '/api/lock')
    await pin.press('6')
    assert.equal((await locked).status(), 200)
    assert.equal(pinRequests, 1)
    await page.waitForSelector('input[name=pin]')
    assert(await page.isVisible('#gate'), 'The login screen must be visible after state 503')
    await page.waitForSelector('input[name=pin]')
    assert.equal(lockStatus, 200)
    assert(!await page.isVisible('#shell'))
    const revoked = await page.request.get('http://127.0.0.1:' + port + '/api/state', {
      headers: {host, 'x-forwarded-host': host, 'x-forwarded-proto': 'https',
        'x-forwarded-for': '192.0.2.1', 'x-agent-window': failedWindow,
        cookie: (await page.context().cookies(origin)).map(c => c.name + '=' + c.value).join('; ')}
    })
    assert.equal(revoked.status(), 401)
    await fill('pin', '000000')
    await page.waitForSelector('#message >> text=Проверьте PIN')
    assert.equal(pinRequests, 2)
    assert.equal(await pin.inputValue(), '')
    disconnect = true
    await fill('pin', '123456')
    await page.waitForSelector('#message >> text=Проверьте соединение')
    assert.equal(pinRequests, 3)
    assert.equal(await pin.inputValue(), '')
    // The first rejected PIN sets a one-second server cooldown.
    await page.waitForTimeout(1100)
    await unlock()
    assert.equal(await page.locator('nav a').count(), 6)
    // Basic access can add channels while paused, but cannot change the global policy.
    await page.route('**/api/state', async route => {
      const response = await route.fetch({url: 'http://127.0.0.1:' + port + '/api/state',
        headers: {...await route.request().allHeaders(), host, 'x-forwarded-host': host,
          'x-forwarded-proto': 'https', 'x-forwarded-for': '192.0.2.1'}})
      const data = await response.json()
      await route.fulfill({json: {...data, permissions: ['basic'], collection_paused: true,
        live_unread: true, rev: 3, catalog: {folders: [], channels: [{id: '1', name: 'Образец', folders: []}]}}})
    }, {times: 1})
    await page.click('#reload')
    await page.waitForSelector('#liveUnread:visible')
    assert(await page.isChecked('#liveUnread'))
    assert(await page.isDisabled('#liveUnread'))
    await page.click('.tile')
    await page.route('**/api/panel/sources', route => route.fulfill({status: 403}), {times: 1})
    const added = page.waitForRequest('**/api/panel/sources')
    await page.click('#apply')
    assert.deepEqual((await added).postDataJSON(), {ids: ['1'], rev: 3, start: 'connected'})
    await page.waitForSelector('#alert:visible')
    await page.click('#undo')
    await page.click('#reload')
    await page.waitForSelector('#liveUnreadSettings', {state: 'hidden'})
    await page.click('nav a[href="#round"]')
    assert.deepEqual(await checkIcon(), beforeLogin)
    await page.waitForSelector('#grid:visible')
    await page.waitForSelector('#viewer [data-ready=true]')
    await page.waitForSelector('[data-vote="1"]:enabled')
    assert(await page.isEnabled('[data-vote="1"]'))
    // The fixture has no collection controls. Check the authenticated transport without closing a round.
    let shrink
    await page.route('**/api/panel/control', async route => {
      const request = route.request()
      shrink = {url: request.url(), method: request.method(), body: request.postDataJSON(),
        window: Boolean(request.headers()['x-agent-window'])}
      await route.fulfill({status: 403})
    }, {times: 1})
    const denied = await page.evaluate(async () => (await window.AgentHub.request('shrink', {round: 7})).status)
    assert.equal(denied, 403)
    assert.deepEqual(shrink, {url: origin + '/api/panel/control', method: 'POST',
      body: {op: 'shrink', round: 7}, window: true})
    await page.click('#lock')
    await page.waitForSelector('input[name=pin]')
    await pin.focus()
    await page.keyboard.insertText('123456')
    await page.keyboard.press('Enter')
    await page.waitForSelector('#shell:visible')
    assert.equal(pinRequests, 5)
    await page.evaluate(() => {
      const real = Date.now
      let offset = 0
      Date.now = () => real() + offset
      window.simulate = ms => {
        window.dispatchEvent(new Event('pagehide'))
        if (!document.querySelector('#shell').hidden) throw Error('visible in background')
        offset += ms
        window.dispatchEvent(new Event('pageshow'))
      }
    })
    await page.evaluate(() => window.simulate(299000))
    await page.waitForSelector('#shell:visible')
    await page.evaluate(() => window.simulate(300000))
    await page.waitForSelector('input[name=pin]')
    await pin.evaluate(field => {
      field.value = '123456'
      field.dispatchEvent(new Event('change'))
      field.form.requestSubmit()
      field.form.requestSubmit()
    })
    await page.waitForSelector('#shell:visible')
    assert.equal(pinRequests, 6)
    await page.click('#lock')
    await pin.waitFor()
    await pin.evaluate(field => {
      field.value = '123456'
      const submit = field.form.querySelector('.primary')
      submit.click()
      submit.click()
    })
    await page.waitForSelector('#shell:visible')
    assert.equal(pinRequests, 7)
    await page.click('#lock')
    await pin.waitFor()
    await pin.evaluate(field => { field.value = '123456' })
    await pin.press('Enter')
    await page.waitForSelector('#shell:visible')
    assert.equal(pinRequests, 8)
    await page.uncheck('#fast')
    await page.waitForSelector('#viewer > div:nth-child(2)[data-ready=failed]', {state:'attached'})
    await page.click('#frames button:nth-child(2)')
    assert(await page.isDisabled('[data-vote="1"]'))
    assert(await page.isDisabled('[data-vote="-1"]'))
    await page.click('[data-vote="0"]')
    await page.click('#frames button:nth-child(1)')
    await page.click('[data-vote="1"]')
    await page.click('#frames button:nth-child(3)')
    await page.waitForSelector('#viewer > div:nth-child(3)[data-ready=true]')
    await page.click('[data-vote="1"]')
    await page.click('#save')
    await page.waitForSelector('#roundCount >> text=1 из 50')
    await page.waitForSelector('#viewer [data-ready=failed]')
    await page.click('#viewer button:has-text("Повторить")')
    await page.waitForSelector('#viewer .clipNote >> text=Первые 0:01 из 1:05')
    await page.waitForSelector('#viewer [data-ready=true]')
    await page.click('[data-vote="-1"]')
    await page.click('#save')
    await page.waitForSelector('#roundCount >> text=2 из 50')
    await page.check('#fast')
    await page.waitForSelector('[data-vote="1"]:enabled')
    const savedOnHide = page.waitForResponse(r => r.url() === origin + '/api/hide')
    await page.evaluate(() => {
      document.querySelector('[data-vote="1"]').click()
      window.dispatchEvent(new Event('pagehide'))
      window.dispatchEvent(new Event('pageshow'))
    })
    assert.equal((await savedOnHide).status(), 200)
    await page.waitForSelector('#roundCount >> text=3 из 50')
    await page.waitForSelector('#devices:visible')
    await page.click('#devices')
    await page.click('#deviceLogout')
    await page.waitForSelector('input[name=login]')
    await fill('login', 'owner')
    await fill('password', 'example password')
    await page.click('form .primary')
    await page.waitForSelector('input[name=code]')
    assert.equal(await page.getAttribute('input[name=code]', 'inputmode'), 'numeric')
    console.log('Public browser checks passed')
  } finally {
    await browser.close()
  }
}
run().catch(error => {
  console.error(error.stack)
  process.exitCode = 1
}).finally(async () => {
  if (service.exitCode !== null || service.signalCode !== null || !service.pid) return
  const stopped = once(service, 'exit')
  service.stdin.end('\n')
  const timeout = setTimeout(() => service.kill(), 5000)
  await stopped
  clearTimeout(timeout)
})
