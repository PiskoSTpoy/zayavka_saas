// Правки по итогам состязательного ревью 17.08 (сторона воркера).
//
// 1) cleanupBatches СНОСИЛ ЖИВУЮ РАССЫЛКУ. batch.ts ставился один раз при
//    создании и не обновлялся, а уборщик смотрел только на возраст, не на done.
//    Пока темп был зашит в воркере (5-15с), часа хватало на ~360 групп. Когда
//    темп стал приходить из Python (8-25с), порог упал до ~218 — а у живого
//    тенанта 278 групп на аккаунте при выключенных пачках. Дальше: /send_status
//    → 404 → Python видит ok=0 → клиенту «Доставлено 0 из 278» (ложь, сообщения
//    уходят) → снимается дедуп и предлагается «пришлите заново» → дубль в сотни
//    WhatsApp-групп поверх ещё идущей рассылки.
// 2) У WhatsApp ИСЧЕЗ НИЖНИЙ ПОРОГ паузы. Раньше воркер физически держал 5с;
//    когда темп стал приходить снаружи, первая версия правки прислала 1-3с —
//    то есть «человечный ритм» на деле УСКОРИЛ рассылку и ослабил анти-бан.
//
// Запуск:  node tests/test_review_fixes.js
const path = require('path');
const os = require('os');
const fs = require('fs');
const Module = require('module');

let ok = 0, fail = 0;
function check(name, cond) {
  if (cond) { ok++; console.log('  [OK] ' + name); }
  else { fail++; console.log('  [FAIL] ' + name); }
}

const routes = { get: {}, post: {} };
const fakeApp = {
  use() {}, get(p, h) { routes.get[p] = h; }, post(p, h) { routes.post[p] = h; },
  listen(port, host, cb) { if (cb) cb(); return { close() {} }; },
};
function fakeExpress() { return fakeApp; }
fakeExpress.json = () => (req, res, next) => next && next();

const handlers = [];
const sendGaps = [];        // фактические паузы между отправками
let lastSendAt = 0;
function makeFakeSocket() {
  const cbs = {};
  const sock = {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: true, me: { name: 'Тест' } } },
    async groupFetchAllParticipating() { return {}; },
    async sendMessage(jid) {
      const now = Date.now();
      if (lastSendAt) sendGaps.push(now - lastSendAt);
      lastSendAt = now;
      return { key: { remoteJid: jid, id: 'M' + sendGaps.length, fromMe: true } };
    },
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
  handlers.push(sock);
  return sock;
}
const fakeBaileys = {
  default: makeFakeSocket,
  useMultiFileAuthState: async () => ({ state: { creds: { registered: false }, keys: {} }, saveCreds: async () => {} }),
  initAuthCreds: () => ({ registered: false, me: undefined }),
  BufferJSON: { replacer: (k, v) => v, reviver: (k, v) => v },
  proto: { Message: { AppStateSyncKeyData: { fromObject: (o) => o } } },
  fetchLatestBaileysVersion: async () => ({ version: [2, 3000, 1] }),
  fetchLatestWaWebVersion: async () => ({ version: [2, 3000, 2] }),
  Browsers: { ubuntu: () => ['Ubuntu', 'Chrome', '120'] },
  DisconnectReason: { loggedOut: 401, badSession: 500, connectionReplaced: 440,
                      multideviceMismatch: 411, forbidden: 403, restartRequired: 515 },
};
const origLoad = Module._load;
Module._load = function (request) {
  if (request === 'express') return fakeExpress;
  if (request === 'pino') return () => ({ level: 'silent', child() { return this; } });
  if (request === '@whiskeysockets/baileys') return fakeBaileys;
  return origLoad.apply(this, arguments);
};

function mockRes() {
  return { _code: 200, body: null, status(c) { this._code = c; return this; }, json(o) { this.body = o; return this; } };
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function connectAccount(id) {
  const res = mockRes();
  await routes.post['/start']({ body: { account_id: id, phone: '79001112233', pair: false } }, res);
  handlers[handlers.length - 1]._emit('connection.update', { connection: 'open' });
}

async function waitDone(batchId, tries = 400) {
  let status;
  for (let i = 0; i < tries; i++) {
    const st = mockRes();
    await routes.get['/send_status']({ query: { batch_id: batchId } }, st);
    status = st.body;
    if (status && status.done) break;
    await sleep(20);
  }
  return status;
}

(async () => {
  process.env.WA_WORKER_PORT = '8796';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'warev-'));
  process.env.WA_SEND_DELAY_MIN_MS = '10';
  process.env.WA_SEND_DELAY_MAX_MS = '20';
  process.env.WA_SEND_DELAY_FLOOR_MS = '10';   // тестовый пол, иначе ждать секунды
  const worker = require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  await connectAccount('91');

  console.log('\n-- 1. Уборщик не трогает НЕЗАВЕРШЁННУЮ рассылку --');
  const src = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'), 'utf8');
  check('в cleanupBatches есть защита незавершённых (!b.done)',
        /if \(!b\.done\)/.test(src));
  check('время уборки считается от ЗАВЕРШЕНИЯ (doneTs), а не от старта',
        /doneTs/.test(src) && /b\.doneTs \|\| b\.ts/.test(src));
  check('незавершённые сносятся только по аварийному потолку (часы, не час)',
        /stuckCutoff/.test(src));
  check('doneTs проставляется в обеих точках завершения',
        (src.match(/batch\.doneTs = Date\.now\(\)/g) || []).length === 2);

  console.log('\n-- 2. Нижний порог паузы для темпа, пришедшего из Python --');
  check('порог объявлен отдельной константой', /SEND_DELAY_FLOOR_MS/.test(src));
  check('порог применяется к пришедшему min', /Math\.max\(SEND_DELAY_FLOOR_MS, req\.body\.delay_min_ms\)/.test(src));
  check('max не может стать меньше min (иначе rnd даст минус)',
        /Math\.max\(askedMin, askedMax\)/.test(src));

  // Живая проверка: просим 1мс, а получить должны не меньше пола (10мс)
  sendGaps.length = 0; lastSendAt = 0;
  const fastRes = mockRes();
  await routes.post['/send']({
    body: { account_id: '91', text: 'быстро', group_ids: ['g1', 'g2', 'g3', 'g4'],
           delay_min_ms: 1, delay_max_ms: 2 },
  }, fastRes);
  const fastSt = await waitDone(fastRes.body.batch_id);
  check('рассылка прошла', fastSt && fastSt.ok === 4);
  check('запрошенную 1мс подняли до пола — паузы не мгновенные',
        sendGaps.length === 3 && sendGaps.every((g) => g >= 8));

  console.log('\n-- 3. Живая (незавершённая) рассылка переживает уборку --');
  // Пауза побольше, чтобы рассылка была ещё в процессе к моменту уборки.
  sendGaps.length = 0; lastSendAt = 0;
  const slowRes = mockRes();
  await routes.post['/send']({
    body: { account_id: '91', text: 'долго', group_ids: ['s1', 's2', 's3', 's4', 's5'],
           delay_min_ms: 200, delay_max_ms: 260 },
  }, slowRes);
  const slowBatch = slowRes.body.batch_id;
  await sleep(120);   // рассылка точно ещё идёт

  // Форсируем уборку: подменяем ts на «час назад» — ровно то, что делало время
  const stMid = mockRes();
  await routes.get['/send_status']({ query: { batch_id: slowBatch } }, stMid);
  check('рассылка ещё НЕ завершена (условия теста соблюдены)',
        stMid.body && stMid.body.done === false);

  if (worker && worker.__test_forceAge) {
    worker.__test_forceAge(slowBatch, 2 * 60 * 60 * 1000);
    worker.__test_cleanup();
    const stAfter = mockRes();
    await routes.get['/send_status']({ query: { batch_id: slowBatch } }, stAfter);
    check('после уборки живая рассылка НА МЕСТЕ (раньше исчезала → «0 из N»)',
          stAfter._code !== 404 && stAfter.body && stAfter.body.error !== 'unknown batch');
  } else {
    check('воркер экспортирует хуки для теста уборки', false);
  }

  const finalSt = await waitDone(slowBatch);
  check('рассылка нормально дошла до конца', finalSt && finalSt.ok === 5);

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
