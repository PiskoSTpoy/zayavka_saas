// Тест реконнект-логики WhatsApp-воркера (переписан 06.08 — «терминальная»
// классификация badSession/connectionReplaced/multideviceMismatch/forbidden
// УБРАНА целиком: node_modules/@whiskeysockets/baileys/lib/Utils/generics.js
// getErrorCodeFromStreamError() отдаёт badSession(500) ДЕФОЛТОМ для любой
// нераспознанной ошибки сервера — это НЕ надёжный признак реально битой
// сессии. Единственный код, который останавливает реконнект насовсем —
// loggedOut (реальный разлогин на телефоне). Всё остальное реконнектим
// бесконечно с бэкоффом — ровно как в проверенном рабочем wa_sender.js
// Арконы (просьба 05.08/06.08: «в Арконе такого нет, почему у нас
// крашится»). Мокаем baileys/express, драйвим connection.update.
// Запуск:  node tests/test_wa_reconnect.js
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

const DR = { loggedOut: 401, forbidden: 403, timedOut: 408, multideviceMismatch: 411,
             connectionClosed: 428, connectionReplaced: 440, badSession: 500,
             unavailableService: 503, restartRequired: 515 };

let socketCount = 0;
let logoutCalls = 0;   // сколько раз реально вызвали sock.logout() (просьба 06.08)
const handlers = [];   // собираем connection.update-колбэки всех созданных сокетов
function makeFakeSocket() {
  socketCount++;
  const cbs = {};
  const sock = {
    ev: { on(ev, fn) { (cbs[ev] = cbs[ev] || []).push(fn); } },
    end() {}, ws: { close() {} },
    authState: { creds: { registered: false } },
    async requestPairingCode() { return 'CODE' + socketCount; },
    async groupFetchAllParticipating() { return {}; },
    async logout() { logoutCalls++; },
    _emit(ev, arg) { for (const fn of (cbs[ev] || [])) fn(arg); },
  };
  handlers.push(sock);
  return sock;
}
const fakeBaileys = {
  default: makeFakeSocket,
  useMultiFileAuthState: async () => ({ state: { creds: { registered: false }, keys: {} }, saveCreds: async () => {} }),
  // Нужны нашему АТОМАРНОМУ хранилищу авторизации (useAtomicAuthState в worker.js):
  // оно пишет ключи через temp+rename, иначе убийство процесса посреди записи
  // оставляло обрезанный creds.json → разлогин → перепривязка → пуш на телефон.
  initAuthCreds: () => ({ registered: false, me: undefined }),
  BufferJSON: { replacer: (k, v) => v, reviver: (k, v) => v },
  proto: { Message: { AppStateSyncKeyData: { fromObject: (o) => o } } },
  fetchLatestBaileysVersion: async () => ({ version: [2, 3000, 1] }),
  fetchLatestWaWebVersion: async () => ({ version: [2, 3000, 2] }),
  Browsers: { ubuntu: () => ['Ubuntu', 'Chrome', '120'] },
  DisconnectReason: DR,
};
const origLoad = Module._load;
Module._load = function (request) {
  if (request === 'express') return fakeExpress;
  if (request === 'pino') return () => ({ level: 'silent', child() { return this; } });
  if (request === '@whiskeysockets/baileys') return fakeBaileys;
  return origLoad.apply(this, arguments);
};
function mockRes() { return { status() { return this; }, json(o) { this.body = o; return this; } }; }

async function connectAccount(id) {
  // pair=false: восстановление — сокет создаётся, кода не просим
  const before = socketCount;
  const res = mockRes();
  await routes.post['/start']({ body: { account_id: id, phone: '79001112233', pair: false } }, res);
  const sock = handlers[handlers.length - 1];
  sock._emit('connection.update', { connection: 'open' });   // registered=true, everConnected=true
  return { sock, createdOne: socketCount === before + 1 };
}

(async () => {
  process.env.WA_WORKER_PORT = '8793';
  process.env.WA_DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'wareconn-'));
  // Реальный бэкофф 10с-180с сделал бы этот тест минутами — ускоряем на порядки,
  // поведение (растущий бэкофф, никогда не dormant) от масштаба не зависит.
  process.env.WA_RECONNECT_BASE_MS = '20';
  process.env.WA_RECONNECT_MAX_MS = '200';
  require(path.join(__dirname, '..', 'app', 'engine', 'wa_worker', 'worker.js'));

  // ── badSession(500)/connectionReplaced(440)/forbidden(403) — БОЛЬШЕ НЕ
  //    терминальные: badSession — дефолтный фолбэк Baileys для нераспознанной
  //    ошибки (см. заголовок файла), а не надёжный признак битой сессии.
  //    Реконнектим их ТОЧНО ТАК ЖЕ, как обычный обрыв (408/428). Нужны
  //    creds.json на диске заранее — иначе фейковый сокет после реконнекта
  //    читал бы wasRegistered=false и ушёл бы по ветке «непривязанный».
  for (const [code, accId, label] of [[DR.badSession, '900', 'badSession(500)'],
                                       [DR.connectionReplaced, '901', 'connectionReplaced(440)'],
                                       [DR.forbidden, '902', 'forbidden(403)']]) {
    const authDir = path.join(process.env.WA_DATA_DIR, accId);
    fs.mkdirSync(authDir, { recursive: true });
    fs.writeFileSync(path.join(authDir, 'creds.json'), JSON.stringify({ registered: true }));
    const acc = await connectAccount(accId);
    const n = socketCount;
    acc.sock._emit('connection.update',
      { connection: 'close', lastDisconnect: { error: { output: { statusCode: code } } } });
    await new Promise(r => setTimeout(r, 250));
    check(`${label} → реконнектит (создан новый сокет), НЕ капитулирует`, socketCount === n + 1);
    const st = mockRes();
    await routes.get['/status']({ query: { account_id: accId } }, st);
    check(`${label} → /status dormant=false после обрыва`, st.body.dormant === false);
  }

  // ── loggedOut (401) → чистим и НЕ реконнектим (единственный настоящий терминал) ──
  const d = await connectAccount('903');
  const nD = socketCount;
  d.sock._emit('connection.update',
    { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.loggedOut } } } });
  await new Promise(r => setTimeout(r, 400));
  check('loggedOut → НЕ реконнектим (ждём явной переподвязки)', socketCount === nD);

  // ── НЕТЕРМИНАЛЬНЫЙ обрыв (connectionClosed/408 и т.п.) — ДОЛЖЕН реконнектить
  //    БЕСКОНЕЧНО (как у Аркона), а НЕ сдаваться в dormant после 1-3 попыток.
  //    Это и есть просьба 05.08: «в Арконе такого нет, почему у нас крашится».
  // creds.json на диске ЗАРАНЕЕ (как для 904 ниже) — иначе фейковый сокет после
  // КАЖДОГО реконнекта читал бы wasRegistered=false (в тесте 'creds.update' не
  // эмитится) и уходил бы по ветке «непривязанный», а не «обычный реконнект».
  const authDir905 = path.join(process.env.WA_DATA_DIR, '905');
  fs.mkdirSync(authDir905, { recursive: true });
  fs.writeFileSync(path.join(authDir905, 'creds.json'), JSON.stringify({ registered: true }));
  const e = await connectAccount('905');
  {
    let n = socketCount;
    for (let round = 1; round <= 5; round++) {
      e.sock._emit('connection.update',
        { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.connectionClosed } } } });
      // ждём достаточно, чтобы прошёл бэкофф (ускорен через env выше) и создался новый сокет
      await new Promise(r => setTimeout(r, 250));
      check(`905 обрыв #${round}: создан НОВЫЙ сокет (реконнект не сдался)`, socketCount === n + 1);
      n = socketCount;
      const st = mockRes();
      await routes.get['/status']({ query: { account_id: '905' } }, st);
      check(`905 обрыв #${round}: /status dormant=false (не капитулировал)`, st.body.dormant === false);
      // следующий обрыв бьём по САМОМУ СВЕЖЕМУ сокету (предыдущий уже заменён)
      const newSock = handlers[handlers.length - 1];
      e.sock = newSock;
    }
  }

  // ── ЯВНАЯ ПЕРЕПОДВЯЗКА уже привязанного номера (клиент нажал «Переподключить»
  //    в кабинете), пока воркер САМ ещё фоново реконнектит его (dormant=false,
  //    никакой terminal-классификации больше нет вообще) — обязана дать
  //    НАСТОЯЩИЙ новый код, а не молча продолжать старый цикл реконнекта. ──
  // Сессия УЖЕ была привязана (creds.json на диске с registered:true) — иначе
  // ensureSocket читает wasRegistered=true и гасит wantPair (см. правку), из-за
  // чего повторный /start pair=true ничего не делал бы для уже привязанного номера.
  const authDir904 = path.join(process.env.WA_DATA_DIR, '904');
  fs.mkdirSync(authDir904, { recursive: true });
  const creds904 = path.join(authDir904, 'creds.json');
  fs.writeFileSync(creds904, JSON.stringify({ registered: true }));
  {
    const before = socketCount;
    const res0 = mockRes();
    await routes.post['/start']({ body: { account_id: '904', phone: '79001112244', pair: false } }, res0);
    check('904: сокет создан (сессия с диска)', socketCount === before + 1);
    const sock = handlers[handlers.length - 1];
    sock._emit('connection.update',
      { connection: 'close', lastDisconnect: { error: { output: { statusCode: DR.badSession } } } });
    // ждём, чтобы ФОНОВЫЙ реконнект (бэкофф ускорен до 20-200мс в тесте) точно
    // успел отработать ДО того как считаем базовый socketCount — иначе гонка
    // между фоновым и явным ensureSocket даёт недетерминированный лишний сокет.
    await new Promise(r => setTimeout(r, 100));

    const st1 = mockRes();
    await routes.get['/status']({ query: { account_id: '904' } }, st1);
    check('904 после badSession: /status dormant=false (фоново реконнектит, не сдался)',
      st1.body.dormant === false);

    const nBefore904 = socketCount;
    const logoutBefore904 = logoutCalls;
    const res1 = mockRes();
    await routes.post['/start']({ body: { account_id: '904', phone: '79001112244', pair: true } }, res1);
    check('904 явная переподвязка: создан НОВЫЙ сокет', socketCount === nBefore904 + 1);
    check('904 явная переподвязка: creds.json СТЁРТ (форсируем настоящий новый код, а не тихий '
      + 'реконнект старой сессии)', !fs.existsSync(creds904));
    check('904 явная переподвязка: пришёл НАСТОЯЩИЙ новый код (не пустой, не завис)',
      !!(res1.body && res1.body.code));
    check('904 явная переподвязка: перед стиранием реально вызвали sock.logout() '
      + '(просьба 06.08 — WhatsApp должен по-настоящему отвязать устройство, а не '
      + 'просто получить локальную зачистку файлов)', logoutCalls === logoutBefore904 + 1);

    const st2 = mockRes();
    await routes.get['/status']({ query: { account_id: '904' } }, st2);
    check('904 после переподвязки: dormant всё ещё false', st2.body.dormant === false);
  }

  try { fs.rmSync(process.env.WA_DATA_DIR, { recursive: true, force: true }); } catch (e) {}
  console.log('\nИтого: OK=' + ok + ' FAIL=' + fail);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('ERR', e && e.stack); process.exit(1); });
