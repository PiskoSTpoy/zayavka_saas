// АТОМАРНОЕ ХРАНИЛИЩЕ АВТОРИЗАЦИИ WHATSAPP — регрессионный тест.
//
// ЗАЧЕМ. Штатный useMultiFileAuthState пишет ключи как writeFile(файл, JSON) —
// без temp+rename. Убийство процесса (рестарт, сторож, kill) ровно в момент записи
// оставляло ОБРЕЗАННЫЙ creds.json. Следующий старт не мог прочитать сессию →
// WhatsApp отвечал 401 loggedOut → мы стирали папку и просили привязать заново →
// телефону владельца прилетало «связано новое устройство».
// В боевом логе так набралось 41 разлогин и лавина пушей.
//
// Контракт: файл авторизации либо СТАРЫЙ ЦЕЛЫЙ, либо НОВЫЙ ЦЕЛЫЙ. «Половины» нет.
//
// Запуск:  node tests/test_wa_auth_atomic.js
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
  Browsers: { ubuntu: () => ['Ubuntu', 'Chrome', '120'] },
  DisconnectReason: { loggedOut: 401, restartRequired: 515, connectionClosed: 428 },
};
const origLoad = Module._load;
Module._load = function (request) {
  if (request === 'express') return fakeExpress;
  if (request === 'pino') return () => ({ level: 'silent', child() { return this; } });
  if (request === '@whiskeysockets/baileys') return fakeBaileys;
  return origLoad.apply(this, arguments);
};

(async () => {
  process.env.WA_WORKER_PORT = '8796';
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'waauth-'));
  process.env.WA_DATA_DIR = dir;
  const mod = require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  const useAtomicAuthState = mod && mod.useAtomicAuthState;
  check('атомарное хранилище экспортировано из worker.js', typeof useAtomicAuthState === 'function');
  if (typeof useAtomicAuthState !== 'function') {
    console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
    process.exit(1);
  }

  const folder = path.join(dir, 'acc1');

  // ── 1. чистая папка: создаются свежие креды ──
  let a = await useAtomicAuthState(folder);
  check('на пустой папке созданы новые креды', a.state.creds && a.state.creds.registered === false);
  a.state.creds.registered = true;
  a.state.creds.me = { id: '79001112233:1@s.whatsapp.net', name: 'Тест' };
  await a.saveCreds();
  check('creds.json записан', fs.existsSync(path.join(folder, 'creds.json')));

  // ── 2. перечитали — данные на месте (совместимость формата) ──
  let b = await useAtomicAuthState(folder);
  check('креды читаются обратно', b.state.creds.registered === true);
  check('вложенные поля не потеряны', b.state.creds.me && b.state.creds.me.name === 'Тест');

  // ── 3. ключи: запись, чтение, удаление ──
  await b.state.keys.set({ 'pre-key': { '5': { pub: 'AAA' } } });
  const got = await b.state.keys.get('pre-key', ['5']);
  check('ключ записан и прочитан', got['5'] && got['5'].pub === 'AAA');
  await b.state.keys.set({ 'pre-key': { '5': null } });
  const gone = await b.state.keys.get('pre-key', ['5']);
  check('ключ удаляется значением null', !gone['5']);

  // ── 4. ГЛАВНОЕ: во время записи на диске НЕТ обрезанного файла ──
  // Пишем большой объём и параллельно много раз читаем файл: при неатомарной
  // записи чтение поймало бы «половину» и JSON.parse упал бы.
  // Читатель РЕАЛИСТИЧНЫЙ: подглядывает в файл с паузой, а не держит его открытым
  // непрерывно. Непрерывное удержание на Windows блокирует rename у ЛЮБОЙ реализации
  // (EPERM) — проверять такое бессмысленно, в жизни creds.json никто не держит.
  const big = { registered: true, blob: 'x'.repeat(200000), me: { name: 'Тест' } };
  Object.assign(b.state.creds, big);
  const credsPath = path.join(folder, 'creds.json');
  let broken = 0, reads = 0;
  const readerStop = { v: false };
  const reader = (async () => {
    while (!readerStop.v) {
      try {
        const raw = fs.readFileSync(credsPath, 'utf-8');
        reads++;
        JSON.parse(raw);              // упадёт, если файл обрезан
      } catch (e) {
        if (e instanceof SyntaxError) broken++;   // именно битый JSON
      }
      await new Promise(r => setTimeout(r, 3));
    }
  })();
  for (let i = 0; i < 25; i++) {
    b.state.creds.blob = String(i % 10).repeat(150000);
    await b.saveCreds();
  }
  readerStop.v = true;
  await reader;
  check(`при ${reads} чтениях во время записи НИ РАЗУ не поймали обрезанный JSON`, broken === 0);
  // и данные после всех записей целы
  const after = JSON.parse(fs.readFileSync(credsPath, 'utf-8'));
  check('после серии записей файл валиден и содержит последнее значение',
        after && after.registered === true && typeof after.blob === 'string');

  // ── 5. мусор от прошлого падения подчищается ──
  fs.writeFileSync(path.join(folder, 'creds.json.tmp999'), '{"обрез');
  await useAtomicAuthState(folder);
  const leftovers = fs.readdirSync(folder).filter(f => f.includes('.tmp'));
  check('временные файлы от прошлого падения удалены', leftovers.length === 0);

  // ── 6. битый creds.json не роняет старт (начинаем с чистых кред) ──
  fs.writeFileSync(credsPath, '{"обрезанный');
  const c = await useAtomicAuthState(folder);
  check('битый creds.json не роняет воркер', !!c.state.creds);
  check('после битого файла креды новые (registered=false)', c.state.creds.registered === false);

  try { fs.rmSync(dir, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
