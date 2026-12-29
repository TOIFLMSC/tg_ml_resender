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
    await page.addInitScript(() => {
      const interval = window.setInterval
      window.setInterval = (callback, ms, ...args) => {
        if (ms === 15000) window.heartbeat = callback
        return interval(callback, ms, ...args)
      }
      const fetch = window.fetch
      window.mediaRequests = 0
      window.streamRequests = 0
      window.fetch = (url, options) => {
        if (url.startsWith('/api/media/')) window.mediaRequests++
        if (url === '/api/media/' + 'd'.repeat(64)) window.streamRequests++
        return fetch(url, options)
      }
    })
    let failedWindow, releasePhoto, lockStatus, hideOnState = false, corruptPhoto = false
    let delayState = false, releaseState, stateCaptured
    let conflict = false, refreshStatus, releaseRefresh
    const staleState = new Promise(resolve => { releaseState = resolve })
    const beforeSave = new Promise(resolve => { stateCaptured = resolve })
    const waitForHeartbeat = new Promise(resolve => { releasePhoto = resolve })
    let release404
    const waitForNextFrame = new Promise(resolve => { release404 = resolve })
    const missing = '/api/media/' + 'b'.repeat(64)
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      const headers = {...await request.allHeaders(), host, 'x-forwarded-host': host,
        'x-forwarded-proto': 'https', 'x-forwarded-for': '192.0.2.1'}
      if (url.pathname === '/api/state' && !failedWindow) {
        failedWindow = headers['x-agent-window']
        return route.fulfill({status: 503})
      }
      if (url.pathname === '/api/state' && hideOnState) {
        hideOnState = false
        await page.evaluate(() => window.dispatchEvent(new Event('pagehide')))
        return route.abort()
      }
      if (url.pathname === '/api/review' && conflict) {
        conflict = false
        return route.fulfill({status: 409})
      }
      if (url.pathname === '/api/state' && refreshStatus) {
        const status = refreshStatus
        refreshStatus = null
        await new Promise(resolve => { releaseRefresh = resolve })
        if (status !== 200) return route.fulfill({status})
      }
      const response = await route.fetch({url: 'http://127.0.0.1:' + port + url.pathname, headers})
      if (url.pathname === '/api/lock') lockStatus = response.status()
      if (url.pathname === '/api/state' && delayState) {
        delayState = false
        stateCaptured()
        await staleState
      }
      if (url.pathname === '/api/media/' + 'a'.repeat(64)) {
        await waitForHeartbeat
        if (corruptPhoto) return route.fulfill({status: 200, contentType: 'image/png', body: 'bad'})
      }
      if (url.pathname === missing) {
        assert.equal(response.status(), 404)
        await waitForNextFrame
      }
      await route.fulfill({response})
    })
    await page.goto(origin)
    const fill = (name, value) => page.fill('input[name=' + name + ']', value)
    const unlock = async () => {
      await fill('pin', '123456')
      await page.click('form .primary')
      await page.waitForSelector('main').catch(async error => {
        console.error('Login status:', await page.textContent('#message'))
        throw error
      })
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
    await fill('pin', '123456')
    await page.click('form .primary')
    await page.waitForFunction(() => document.querySelector('#message').textContent !== '')
    assert(await page.isVisible('#gate'), 'The login screen must be visible after state 503')
    assert.equal(await page.textContent('#message'), 'Проверьте соединение')
    await page.waitForSelector('input[name=pin]')
    assert.equal(lockStatus, 200)
    assert(!await page.isVisible('main'))
    const revoked = await page.request.get('http://127.0.0.1:' + port + '/api/state', {
      headers: {host, 'x-forwarded-host': host, 'x-forwarded-proto': 'https',
        'x-forwarded-for': '192.0.2.1', 'x-agent-window': failedWindow,
        cookie: (await page.context().cookies(origin)).map(c => c.name + '=' + c.value).join('; ')}
    })
    assert.equal(revoked.status(), 401)
    await unlock()
    const checkVotes = async ready => {
      assert.equal(await page.isEnabled('[data-vote="1"]'), ready)
      assert.equal(await page.isEnabled('[data-vote="-1"]'), ready)
      assert(await page.isEnabled('[data-vote="0"]'))
    }
    await checkVotes(false)
    await page.evaluate(() => window.heartbeat())
    assert.equal(await page.evaluate(() => window.mediaRequests), 1, 'Heartbeat duplicated the pending frame')
    releasePhoto()
    await page.waitForFunction(() => document.querySelector('#media img')?.naturalWidth === 80)
    await page.waitForSelector('[data-vote="1"]:enabled')
    await checkVotes(true)
    const pending = page.waitForRequest(request => request.url() === origin + missing)
    const delayed = page.waitForResponse(response => response.url() === origin + missing)
    await page.click('#frames button:nth-child(2)')
    await pending
    await page.click('#frames button:nth-child(3)')
    await page.waitForFunction(() => document.querySelector('#media video')?.videoWidth === 160)
    release404()
    await delayed
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    assert.equal(await page.locator('#media video').evaluate(video => video.videoWidth), 160)
    await page.click('#frames button:nth-child(2)')
    await page.waitForSelector('#media >> text=Вложение пока недоступно')
    await checkVotes(false)
    const beforeRetry = await page.evaluate(() => window.mediaRequests)
    await page.evaluate(() => window.heartbeat())
    assert.equal(await page.evaluate(() => window.mediaRequests), beforeRetry + 1)
    corruptPhoto = true
    await page.click('#frames button:first-child')
    await page.waitForSelector('#media >> text=Не удалось открыть вложение')
    await checkVotes(false)
    corruptPhoto = false
    await page.click('#frames button:first-child')
    for (const [width, height] of [[375,667], [390,844], [820,1180], [1180,820]]) {
      await page.setViewportSize({width, height})
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    }
    await page.click('#lock')
    await page.waitForSelector('input[name=pin]')
    assert(!await page.isVisible('input[name=login]'))
    await unlock()
    await page.reload()
    hideOnState = true
    const hiding = page.waitForResponse(response => response.url() === origin + '/api/hide')
    await fill('pin', '123456')
    await page.click('form .primary')
    assert.equal((await hiding).status(), 200)
    assert(!await page.isVisible('main'))
    assert.equal(await page.textContent('#message'), '')
    await page.evaluate(() => window.dispatchEvent(new Event('pageshow')))
    await page.waitForSelector('main')
    await page.evaluate(() => {
      const real = Date.now
      let offset = 0
      Date.now = () => real() + offset
      window.simulate = ms => {
        window.dispatchEvent(new Event('pagehide'))
        if (!document.querySelector('main').hidden) throw Error('visible in background')
        offset += ms
        window.dispatchEvent(new Event('pageshow'))
      }
    })
    await page.evaluate(() => window.simulate(299000))
    await page.waitForSelector('main')
    await page.evaluate(() => window.simulate(300000))
    await page.waitForSelector('input[name=pin]')
    await unlock()
    await page.click('[data-vote="1"]')
    await page.click('[data-vote="0"]')
    await page.waitForFunction(() => document.querySelector('#media video')?.readyState >= 2)
    await page.click('[data-vote="1"]')
    delayState = true
    await page.evaluate(() => { window.pendingRefresh = window.heartbeat() })
    await beforeSave
    await page.click('#save')
    await page.waitForSelector('#status >> text=1 из 50')
    assert.equal(await page.evaluate(() => window.streamRequests), 0, 'Video fetched before duration metadata')
    await page.waitForSelector('#media >> text=Готовим видео')
    await checkVotes(false)
    await page.evaluate(() => window.heartbeat())
    await page.waitForSelector('#media >> text=Первые 0:01 из 1:05')
    await page.waitForFunction(() => document.querySelector('#media video')?.readyState >= 2)
    assert.equal(await page.evaluate(() => window.streamRequests), 1)
    await page.click('[data-vote="-1"]')
    releaseState()
    await page.evaluate(() => window.pendingRefresh)
    assert.equal(await page.getAttribute('[data-vote="-1"]', 'aria-pressed'), 'true')
    for (const status of [401, 503, 200]) {
      conflict = true
      refreshStatus = status
      const refreshing = page.waitForRequest(request => request.url() === origin + '/api/state')
      await page.click('#save')
      await refreshing
      assert(!await page.isVisible('#card'))
      assert(await page.isDisabled('#save'))
      assert.equal(await page.locator('#media > *').count(), 0)
      await page.evaluate(() => {
        document.querySelector('[data-vote="0"]').click()
        document.querySelector('#save').click()
      })
      releaseRefresh()
      if (status !== 200) {
        await page.waitForSelector('input[name=pin]')
        assert(!await page.isVisible('main'))
        await unlock()
      }
      await page.click('[data-vote="-1"]')
    }
    await page.click('#save')
    await page.waitForSelector('#card', {state:'hidden'})
    await page.click('#devices')
    await page.click('#logout')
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
