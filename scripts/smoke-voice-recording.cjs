// Run with the app on port 3000 and Playwright installed. Exercise real Chromium
// audio, MediaRecorder and IndexedDB with local interview and storage fixtures.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH,
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'],
  });
  try {
    const page = await browser.newPage({baseURL: 'http://127.0.0.1:3000', reducedMotion: 'reduce'});
    page.setDefaultTimeout(12000);
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.addInitScript(() => {
      localStorage.setItem('mimas-candidate-token', 'fixture');
      window.tracks = [];
      const devices = navigator.mediaDevices;
      const get = devices.getUserMedia.bind(devices);
      devices.getUserMedia = async options => {
        const stream = await get(options);
        window.tracks.push(...stream.getTracks());
        return stream;
      };
    });
    const button = name => page.getByRole('button', {name, exact: true});
    const profession = {id: 'cashier', name: 'Продавец-кассир'};
    const profile = {role: profession.name, profession_id: profession.id, name: 'QA', stack: [profession.name]};
    const session = {phase: 'CREATED', questions: [], answers: [], recording_status: 'uploading'};
    const report = {skills: [], overall_technical_summary: 'Проверка', answer_reviews: []};
    const access = {id: 'interview', token: 'fixture'};
    const parts = [];
    let completed = null;
    await page.route('**/api/**', route => {
      const req = route.request();
      const path = new URL(req.url()).pathname.replace('/api/ai/sessions/interview', '');
      const ok = json => route.fulfill({json});
      switch (path) {
        case '/api/market/me':
          return ok({profile, interested_opportunity_ids: [],
            general_assessments: session.report ? {cashier: session} : {}});
        case '/api/market/opportunities': return ok([]);
        case '/api/market/professions': return ok([profession]);
        case '/api/ai/general-sessions': return ok(access);
        case '/monitor/status': return ok({enabled: false, observations: []});
        case '/events': return ok({accepted: true});
        case '/start': session.phase = 'WAITING_FOR_ANSWER'; return ok(session);
        case '': return ok(session);
        case '/recording/url': return ok({url: '/api/fixture.webm'});
        case '/api/fixture.webm': {
          const body = parts[0];
          return route.fulfill({status: 206, headers: {
            'Content-Type': 'video/webm', 'Accept-Ranges': 'bytes',
            'Content-Range': 'bytes 0-' + (body.length-1) + '/' + body.length,
          }, body});
        }
        case '/recording/status': return ok({status: session.recording_status});
        case '/recording/init': return ok({upload_id: 'test', direct_upload: false, status: session.recording_status});
        case '/recording/parts/1':
        case '/recording/parts/2':
        case '/recording/parts/3':
          if (req.method() !== 'PUT' || req.headers()['x-interview-token'] !== access.token) errors.push('Wrong upload authorization');
          parts.push(req.postDataBuffer());
          if (parts.length <= 2) return route.fulfill({status: 503, json: {detail: 'Offline'}});
          return ok({etag: '"etag"'});
        case '/recording/complete':
          completed = req.postDataJSON();
          session.recording_status = 'completed';
          return ok({status: 'completed'});
        default: errors.push(path); return route.abort();
      }
    });
    await page.routeWebSocket('**/voice', ws => {
      const send = obj => ws.send(JSON.stringify(obj));
      const ask = () => {
        const q = {text: 'Вопрос ' + (session.questions.length + 1), id: 'q' + session.questions.length};
        session.questions.push(q);
        session.current_question = q;
        send({type: 'state', session});
        send({type: 'transcript', speaker: 'mimas', text: q.text});
        const samples = session.questions.length === 1 ? 44100 * 4 : 4410;
        send({type: 'audio', audio: Buffer.alloc(samples * 2).toString('base64')});
        send({type: 'speech_stopped'});
      };
      ws.onMessage(raw => {
        const message = JSON.parse(raw);
        if (message.type === 'auth') {
          send({type: 'ready', sample_rate: 44100});
          ask();
        } else if (message.type === 'finish_answer') {
          session.answers.push({text: 'Ответ', question_id: session.current_question.id});
          if (session.answers.length === 1) ask();
          else {
            Object.assign(session, {phase: 'COMPLETED', current_question: null, report});
            send({type: 'state', session});
          }
        }
      });
    });

    await page.goto('/?view=candidate');
    await button('Начать общее интервью').click();
    await page.locator('.market-general-consent input').first().check();
    await button('Проверить устройства и продолжить').click();
    await button('Начать разговор').click();
    // Interrupt while already-received audio is still playing in the browser.
    await button('Прервать реплику').click();
    for (let i = 0; i < 2; i++) {
      await page.locator('[data-voice-ptt]:enabled').waitFor();
      await page.keyboard.down('Space');
      await page.waitForTimeout(600);
      await page.keyboard.up('Space');
    }
    await button('Повторить загрузку видео').waitFor();
    assert.equal(await button('Посмотреть запись').count(), 0);
    assert.deepEqual(await page.evaluate(() => window.tracks.map(t => t.readyState)), ['ended', 'ended']);
    await page.reload();
    await button('Открыть общий отчёт').click();
    await button('Повторить загрузку видео').click();
    await button('Посмотреть запись').waitFor();
    assert.equal(await page.evaluate(() => window.tracks.length), 0);
    assert.equal(parts.length, 3);
    assert.ok(parts[0].length > 1000 && parts[0].equals(parts[2]));
    assert.deepEqual(completed, {parts: [{part_number: 1, etag: '"etag"'}], interrupted: false});
    await button('Посмотреть запись').click();
    await page.waitForFunction(() => {
      const v = document.querySelector('.ai-report-video video');
      return v && v.duration > 0 && Number.isFinite(v.duration) && !v.seeking && v.currentTime === 0;
    });
    const video = page.locator('.ai-report-video video');
    await video.evaluate(v => {v.muted = true; v.currentTime = v.duration / 2; return v.play();});
    await page.waitForFunction(() => {
      const v = document.querySelector('.ai-report-video video');
      return v.currentTime > v.duration / 2 && v.videoWidth > 0;
    });

    // Simulate an interrupted upload saved by the old recorder. The middle
    // part exceeds the relay cap. The confirmed prefix must not be sent twice.
    await page.evaluate(async () => {
      const db = await new Promise(resolve => {
        indexedDB.open('mimas-interview-recordings').onsuccess = e => resolve(e.target.result);
      });
      const sessionId = 'interview';
      const mib = 1024 * 1024;
      const tx = db.transaction(['parts','meta'], 'readwrite');
      tx.objectStore('meta').put({sessionId, completed: false, started: true, uploadId: 'test', partSize: 5 * mib});
      for (const [partNumber, size] of [[1,6], [2,11], [3,1]]) {
        const blob = new Blob([new Uint8Array(size * mib).fill(partNumber)]);
        tx.objectStore('parts').put({sessionId, key: sessionId + ':part:' + partNumber,
          partNumber, blob, etag: partNumber === 1 ? '"saved"' : undefined});
      }
      await new Promise((resolve, reject) => {tx.oncomplete = resolve; tx.onabort = reject;});
      db.close();
    });
    session.recording_status = 'uploading';
    completed = null;
    await page.reload();
    await button('Открыть общий отчёт').click();
    await button('Повторить загрузку видео').click();
    await button('Посмотреть запись').waitFor();
    const mib = 1024 * 1024;
    assert.deepEqual(parts.slice(3).map(p => p.length), [5 * mib, 7 * mib]);
    assert.ok(Buffer.concat(parts.slice(3)).equals(Buffer.concat([Buffer.alloc(11 * mib, 2), Buffer.alloc(mib, 3)])));
    assert.deepEqual(completed, {interrupted: true, parts: [
      {part_number: 1, etag: '"saved"'}, {part_number: 2, etag: '"etag"'}, {part_number: 3, etag: '"etag"'},
    ]});
    assert.deepEqual(errors, []);
    console.log('PASS voice interruption, device release, report, offline retry after reload byte-for-byte video recovery and WebM seeking');
  } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
