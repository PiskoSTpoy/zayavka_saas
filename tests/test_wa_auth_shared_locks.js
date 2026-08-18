// ЗАМКИ ХРАНИЛИЩА АВТОРИЗАЦИИ — ОДНИ НА ПРОЦЕСС, А НЕ НА СОКЕТ.
//
// ЗАЧЕМ (разбор 10.08). Владельцу раз в ~50 минут прилетал пуш
// «Синхронизация с WhatsApp Business на Google Chrome (Ubuntu) завершена»,
// притом что новых привязок не было вообще (qr_count=0, ни одного 401 в логе).
//
// Цепочка, установленная по исходникам Baileys и подтверждённая боевым логом:
//   сервер рвёт сессию (`stream:error` с `<ack/>`, ровно ~3000 с)
//   → мы поднимаем НОВЫЙ сокет на тот же accountId
//   → старый и новый пишут ключи в ОДИН файл сессии без синхронизации
//   → Signal-состояние портится, 4–6 входящих не расшифровываются (Bad MAC)
//   → на ПЕРВОЙ неудаче библиотека просит переслать сообщение у ТЕЛЕФОНА
//     (messages-recv.js:98-101 → messages-send.js:210-214,
//      `category:'peer', push_priority:'high_force'`)
//   → телефон просыпается, догружает и рапортует «синхронизация завершена».
//
// КОРЕНЬ: `const locks = new Map()` стоял ВНУТРИ useAtomicAuthState, а функция
// зовётся заново на каждое пересоздание сокета. В штатном Baileys эта карта —
// на уровне МОДУЛЯ (lib/Utils/use-multi-file-auth-state.js:11), одна на процесс.
//
// Контракт: два хранилища, полученные РАЗНЫМИ вызовами для ОДНОЙ папки, обязаны
// делить очередь записи — параллельные записи не должны перемешиваться.
//
// Запуск:  node tests/test_wa_auth_shared_locks.js
const path = require('path');
const os = require('os');
const fs = require('fs');
const Module = require('module');

let ok = 0, fail = 0;
function check(name, cond) {
  if (cond) { ok++; console.log('  [OK] ' + name); }
  else { fail++; console.log('  [FAIL] ' + name); }
}

// ── заглушки, чтобы worker.js поднялся без сети ──
const routes = { get: {}, post: {} };
const fakeApp = {
  use() {}, get(p, h) { routes.get[p] = h; }, post(p, h) { routes.post[p] = h; },
  listen(port, host, cb) { if (cb) cb(); return { close() {} }; },
};
function fakeExpress() { return fakeApp; }
fakeExpress.json = () => (req, res, next) => next && next();

const fakeBaileys = {
  default: () => ({ ev: { on() {} }, end() {}, ws: { close() {} } }),
  useMultiFileAuthState: async () => ({ state: { creds: {}, keys: {} }, saveCreds: async () => {} }),
  initAuthCreds: () => ({ registered: false, noiseKey: { private: 'k' } }),
  BufferJSON: { replacer: (k, v) => v, reviver: (k, v) => v },
  proto: { Message: { AppStateSyncKeyData: { fromObject: (o) => o } } },
  fetchLatestBaileysVersion: async () => ({ version: [2, 3000, 1] }),
  fetchLatestWaWebVersion: async () => ({ version: [2, 3000, 2] }),
  Browsers: { ubuntu: (b) => ['Ubuntu', b, '22.04.4'] },
  DisconnectReason: { loggedOut: 401, restartRequired: 515, connectionClosed: 428, timedOut: 408 },
  makeCacheableSignalKeyStore: (k) => k,
};

const origResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (request === 'express') return 'FAKE_EXPRESS';
  if (request === '@whiskeysockets/baileys' || request === 'baileys') return 'FAKE_BAILEYS';
  if (request === 'pino') return 'FAKE_PINO';
  return origResolve.call(this, request, ...rest);
};
require.cache['FAKE_EXPRESS'] = { id: 'FAKE_EXPRESS', filename: 'FAKE_EXPRESS', loaded: true, exports: fakeExpress };
require.cache['FAKE_BAILEYS'] = { id: 'FAKE_BAILEYS', filename: 'FAKE_BAILEYS', loaded: true, exports: fakeBaileys };
const fakePino = () => { const l = { info() {}, warn() {}, error() {}, debug() {}, trace() {}, child: () => l, level: 'silent' }; return l; };
require.cache['FAKE_PINO'] = { id: 'FAKE_PINO', filename: 'FAKE_PINO', loaded: true, exports: fakePino };

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-locks-'));
process.env.WA_DATA_DIR = dir;
process.env.WA_WORKER_PORT = '0';

const { useAtomicAuthState } = require('../app/engine/wa_worker/worker.js');

(async () => {
  console.log('── Гонка записи между «старым» и «новым» сокетом ──');
  const folder = path.join(dir, 'acc1');
  fs.mkdirSync(folder, { recursive: true });

  // Два хранилища для ОДНОЙ папки — ровно то, что происходит при пересоздании
  // сокета: ensureSocket зовёт useAtomicAuthState заново, старый объект жив.
  const A = await useAtomicAuthState(folder);   // «старый сокет»
  const B = await useAtomicAuthState(folder);   // «новый сокет»

  check('оба хранилища читают одну папку', !!A.state && !!B.state);

  // Пишем ОДИН И ТОТ ЖЕ ключ из обоих «сокетов» параллельно, много раз.
  // Если очередь записи общая — файл всегда остаётся валидным JSON и содержит
  // значение одного из писателей целиком. Если у каждого своя очередь —
  // записи налезают друг на друга.
  const N = 40;
  const jobs = [];
  for (let i = 0; i < N; i++) {
    const big = 'A'.repeat(4000) + i;
    const small = 'B'.repeat(4000) + i;
    jobs.push(A.state.keys.set({ 'pre-key': { '7': { v: big } } }));
    jobs.push(B.state.keys.set({ 'pre-key': { '7': { v: small } } }));
  }
  await Promise.all(jobs);

  const f = path.join(folder, 'pre-key-7.json');
  check('файл ключа существует после гонки', fs.existsSync(f));

  const raw = fs.readFileSync(f, 'utf-8');
  let parsed = null, parseErr = null;
  try { parsed = JSON.parse(raw); } catch (e) { parseErr = e; }
  check('файл — валидный JSON, а не перемешанные записи', parsed !== null,
        parseErr && parseErr.message);

  const v = parsed && parsed.v ? String(parsed.v) : '';
  check('значение принадлежит ОДНОМУ писателю целиком (нет склейки A и B)',
        !!v && !(v.includes('A') && v.includes('B')));
  check('значение не обрезано (полная длина)', v.length >= 4000);

  // Дочитывание через второе хранилище видит то, что записало первое —
  // подтверждение, что они работают с одним состоянием на диске.
  await A.state.keys.set({ 'pre-key': { '9': { v: 'от-старого-сокета' } } });
  const got = await B.state.keys.get('pre-key', ['9']);
  check('второе хранилище читает запись первого', got['9'] && got['9'].v === 'от-старого-сокета');

  console.log('\n── Устаревший писатель не затирает более новую запись ──');
  // ЭТО И ЕСТЬ БОЕВОЙ СЦЕНАРИЙ. Сокеты у нас сменяются, а обработчики старого
  // ещё живы. Общая очередь гарантирует FIFO: чья запись начата позже — та и
  // ляжет последней. При отдельных очередях медленная запись СТАРОГО сокета
  // спокойно приземляется ПОСЛЕ быстрой записи нового и возвращает на диск
  // устаревшие ключи — Signal-состояние разъезжается с тем, что уже ушло на
  // сервер, и входящие перестают расшифровываться.
  //
  // Проверяем детерминированно и многократно: старый пишет ТЯЖЁЛОЕ значение,
  // сразу следом новый — ЛЁГКОЕ. Побеждать обязан новый, каждый раз.
  let stale = 0, broken = 0;
  const ROUNDS = 12;
  for (let r = 0; r < ROUNDS; r++) {
    const pOld = A.state.keys.set({ 'pre-key': { '11': { v: 'СТАРЫЙ' + 'x'.repeat(60000) } } });
    const pNew = B.state.keys.set({ 'pre-key': { '11': { v: 'НОВЫЙ' } } });
    await Promise.all([pOld, pNew]);
    // Битый файл ловим отдельно: на СТАРОМ коде (замки на каждый сокет) две
    // параллельные записи в один путь оставляли на диске нечитаемый JSON —
    // именно так портилось Signal-состояние и появлялись Bad MAC.
    try {
      const cur = JSON.parse(fs.readFileSync(path.join(folder, 'pre-key-11.json'), 'utf-8'));
      if (!String(cur.v).startsWith('НОВЫЙ')) stale++;
    } catch (e) {
      broken++;
    }
  }
  check(`файл ключа ни разу не побился (${ROUNDS} раундов, битых: ${broken})`, broken === 0);
  check(`последней всегда остаётся более новая запись (откатов к старой: ${stale})`,
        stale === 0);

  try { fs.rmSync(dir, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
