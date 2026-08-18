// -*- Мультиаккаунтный WhatsApp-воркер (Baileys) с HTTP-управлением. -*-
//
// Один Node-процесс держит СКОЛЬКО УГОДНО WhatsApp-аккаунтов (по account_id),
// у каждого своя папка авторизации data/wa_auth/<account_id>/. Питон-движок
// управляет им по HTTP (см. app/engine/wa_adapter.py):
//   POST /start   {account_id, phone}          -> код привязки (8 цифр)
//   GET  /status  ?account_id=                 -> {registered, connected, code}
//   GET  /groups  ?account_id=                 -> [{group_id, title}]
//   POST /send    {account_id, text, group_ids}-> рассылка (в фоне, с паузами)
//
// Логин WhatsApp — по КОДУ ПРИВЯЗКИ: мы генерим 8-значный код, клиент вводит его
// в приложении (Связанные устройства -> Привязать по номеру телефона). Это
// противоположно TG/MAX (там код приходит клиенту), поэтому код мы ПОКАЗЫВАЕМ.

const express = require('express');
const path = require('path');
const fs = require('fs');
const pino = require('pino');
const baileys = require('@whiskeysockets/baileys');

const makeWASocket = baileys.default;
const { useMultiFileAuthState, fetchLatestBaileysVersion, fetchLatestWaWebVersion, Browsers, DisconnectReason } = baileys;

// ── Таймстемпы в лог (разбор 07.08) ──────────────────────────────────────────
// stdout воркера пишется в data/wa_worker.log как есть (wa_adapter.py: open(...,'a'),
// stdout=self._log_fh). До этой правки строки были голые: «[wa 9] подключён»,
// «[wa 9] закрыт (code=428)». Из-за этого НЕВОЗМОЖНО отличить «6 обрывов равномерно
// за 14 часов» от «6 обрывов подряд за 5 минут» — в файле это выглядит одинаково.
// Любой разбор частоты обрывов и любая калибровка пауз между попытками без времени
// строятся на догадках, что и произошло 06-07.08. Оборачиваем console один раз.
for (const level of ['log', 'error', 'warn']) {
  const orig = console[level].bind(console);
  console[level] = (...args) => orig(`[${new Date().toISOString()}]`, ...args);
}

// Живая версия WhatsApp Web с кэшем на час. КОРНЕВАЯ ПРИЧИНА «не удалось связать
// устройство»: fetchLatestBaileysVersion() отдаёт ВШИТУЮ в пакет версию (у нас
// [2,3000,1043857760], помечена isLatest:true, но по факту устаревшая), а
// WhatsApp отвергает привязку со старой версией клиента и роняет сокет в 408.
// fetchLatestWaWebVersion() читает АКТУАЛЬНУЮ версию с web.whatsapp.com/sw.js
// ([2,3000,1044225050] — новее). Берём её, а если сеть/парсинг подвели —
// откатываемся на вшитую (лучше устаревшая, чем никакой).
let _waVersionCache = null;  // { version:[..], ts:ms }
// Потолок ожидания живой версии WA Web. Ниже connectTimeoutMs сокета: узнать версию —
// вспомогательный шаг, он не имеет права стоить дороже самого подключения.
const WA_VERSION_TIMEOUT_MS = parseInt(process.env.WA_VERSION_TIMEOUT_MS || '8000', 10);
async function getWaVersion() {
  const now = Date.now();
  if (_waVersionCache && now - _waVersionCache.ts < 3600 * 1000) {
    return _waVersionCache.version;
  }
  let version = null;
  try {
    // ТАЙМАУТ ОБЯЗАТЕЛЕН (разбор 07.08). Внутри это axios.get('https://web.whatsapp.
    // com/sw.js') БЕЗ таймаута (дефолт axios в Node = 0, то есть ждать вечно), и
    // connectTimeoutMs Baileys на этот запрос не распространяется. Вызов стоит ДО
    // makeWASocket, поэтому зависание здесь замораживает реконнект ещё до создания
    // сокета: не будет ни 'open', ни 'close', ни строки в логе — аккаунт просто
    // молча висит «не в сети», dormant остаётся false, и Python через 20 минут шлёт
    // клиенту то же ложное «не может переподключиться». Это второй, независимый от
    // разлогина, генератор той же жалобы.
    const r = typeof fetchLatestWaWebVersion === 'function'
      ? await Promise.race([
          fetchLatestWaWebVersion({}),
          sleep(WA_VERSION_TIMEOUT_MS).then(() => null),
        ])
      : null;
    if (r && r.version && !r.error) version = r.version;
    else if (r === null) console.error('[wa] fetchLatestWaWebVersion не ответила за '
      + `${WA_VERSION_TIMEOUT_MS}мс — беру вшитую версию`);
  } catch (e) {
    console.error('[wa] fetchLatestWaWebVersion не удалась:', e && e.message);
  }
  if (!version) {
    try { ({ version } = await fetchLatestBaileysVersion()); } catch (e) {}
  }
  if (version) _waVersionCache = { version, ts: now };
  return version;
}

const PORT = parseInt(process.env.WA_WORKER_PORT || '8799', 10);
const DATA_DIR = process.env.WA_DATA_DIR || path.join(__dirname, '..', '..', '..', 'data', 'wa_auth');
fs.mkdirSync(DATA_DIR, { recursive: true });

// Пауза между сообщениями рассылки (анти-бан). Настраивается через окружение —
// в проде НЕ трогать (5-15с — сознательный анти-спам темп), но тестам нужно
// проверять реальный HTTP-цикл /send без ожидания реальных секунд.
const SEND_DELAY_MIN_MS = parseInt(process.env.WA_SEND_DELAY_MIN_MS || '5000', 10);
const SEND_DELAY_MAX_MS = parseInt(process.env.WA_SEND_DELAY_MAX_MS || '15000', 10);
// НИЖНИЙ ПОРОГ для темпа, пришедшего из Python. До 17.08 темп задавал только
// воркер, и пол в 5с был физической гарантией. Теперь Python его диктует — и
// вместе с этим исчезла защита от того, что где-то выше по коду появится
// слишком резвый профиль (первая версия правки как раз прислала 1-3с). Пол —
// последняя линия обороны воркера: он не знает и не должен знать, почему
// Python попросил быстрее, но в WhatsApp пачками по секунде не шлёт никто.
const SEND_DELAY_FLOOR_MS = parseInt(process.env.WA_SEND_DELAY_FLOOR_MS || '3000', 10);

// Бэкофф реконнекта нетерминальных обрывов (сеть моргнула и т.п.) — тоже
// настраивается через окружение по тем же причинам, что и SEND_DELAY_* выше:
// тестам нужно проверять бесконечный ретрай без ожидания реальных 10-180с.
const RECONNECT_BASE_MS = parseInt(process.env.WA_RECONNECT_BASE_MS || '10000', 10);
// 30 минут, не 3 — инцидент 06.08 вечер: потолок 180с без верхнего окна давал
// ~20 попыток соединения в час на застрявший аккаунт, и WhatsApp расценил это
// как автоматизированную атаку (см. комментарий у места использования ниже).
const RECONNECT_MAX_MS = parseInt(process.env.WA_RECONNECT_MAX_MS || '1800000', 10);
// Сколько соединение обязано продержаться, чтобы считаться УСПЕШНЫМ и обнулить серию
// неудач. 2 минуты. Снизу ограничение жёсткое: должно быть заметно больше окна
// keepalive (keepAliveIntervalMs 30с + 5с у Baileys = ~35с), иначе сессия, умершая на
// первом же пропущенном keepalive, зачлась бы «стабильной» — то есть ровно тот флап,
// который мы ловим, проскакивал бы мимо. Сверху: наблюдаемая живая сессия держится
// десятками минут, так что порог в 2 минуты в разы ниже нормы — все сегодняшние
// обрывы по-прежнему восстанавливаются за 10 секунд, для клиента ничего не меняется.
const RECONNECT_STABLE_MS = parseInt(process.env.WA_RECONNECT_STABLE_MS || '120000', 10);
// Потолок паузы для ФЛАПА (сокет успевал открыться). 5 минут — сознательно СТРОГО
// МЕНЬШЕ _WA_STUCK_SEC (20 мин) в manager.py: иначе правильно отработавший бэкофф сам
// бы породил клиенту сообщение «не в сети 20 минут». Лестница флапа:
// 10→20→40→80→160→300→300с. Полный потолок RECONNECT_MAX_MS остаётся для случая,
// когда сокет вообще не открывается (WhatsApp реально недоступен).
const RECONNECT_FLAP_MAX_MS = parseInt(process.env.WA_RECONNECT_FLAP_MAX_MS || '300000', 10);

// Как часто повторять серверу «это устройство неактивно» (presence 'unavailable').
// Baileys шлёт его один раз за сокет и больше не возвращается к теме — а живём мы
// сутками. Минута выбрана как компромисс: реже — дольше окно, в котором WhatsApp
// может считать нас активным и не слать пуш владельцу; чаще — лишний трафик на
// ровном месте. Ноль полностью выключает повтор (останется одноразовый от Baileys).
const OFFLINE_PRESENCE_MS = parseInt(process.env.WA_OFFLINE_PRESENCE_MS || '60000', 10);

// Сколько живёт сокет привязки (и его код) до таймаута. Совпадает с ожиданием
// кабинета (_wa_wait timeout=180с): у клиента есть все 3 минуты ввести код, а
// сокет за это время не умрёт и не «протухнет» показанный код.
const PAIR_WINDOW_MS = 180000;

// СТРАХОВКА: воркер держит ВСЕ WhatsApp-аккаунты сразу. Любая необработанная
// ошибка в промисе Baileys раньше убивала процесс целиком — один разлогиненный
// номер уносил рабочие. Логируем и продолжаем работать.
process.on('unhandledRejection', (reason) => {
  console.error('[wa] необработанная ошибка промиса:', (reason && reason.message) || reason);
});
process.on('uncaughtException', (err) => {
  console.error('[wa] необработанное исключение:', (err && err.stack) || err);
});

const logger = pino({ level: 'silent' });
const accounts = {}; // account_id -> { sock, connected, registered, code, phone, starting }
// Результаты рассылок по batch_id: Python опрашивает их через GET /send_status,
// чтобы знать РЕАЛЬНО доставленные и провалившиеся группы (а не «принято в работу»).
const sendBatches = {};

// НЕ УДАЛЯТЬ ЖИВУЮ РАССЫЛКУ. Раньше здесь стояло `ts < cutoff` без проверки
// done, а batch.ts ставится ОДИН раз при создании и не обновляется. Пока темп
// был зашит в воркере (5-15с, среднее 10с), часа хватало на ~360 групп и до
// беды не доходило. 17.08 темп стал приходить из Python (8-25с, среднее 16.5с) —
// и порог упал до ~218 групп. У тенанта 6 их 278 на одном аккаунте при
// выключенных пачках: рассылка идёт ~76 минут, а запись сносилась на 60-й.
// Дальше по цепочке: GET /send_status → 404 → wa_adapter видит «unknown batch»
// → возвращает ok=0 → клиенту «Доставлено 0 из 278» (ложь, сообщения уходят) →
// снимается дедуп и предлагается «пришлите заявку заново» → человек шлёт, и те
// же 278 WhatsApp-групп получают заявку ВТОРОЙ раз, поверх ещё идущей первой.
// Дубль в сотни групп — ровно то, за что банят номер.
function cleanupBatches() {
  const now = Date.now();
  const doneCutoff = now - 60 * 60 * 1000;        // час после ЗАВЕРШЕНИЯ
  const stuckCutoff = now - 12 * 60 * 60 * 1000;  // аварийный потолок для зависших
  for (const id of Object.keys(sendBatches)) {
    const b = sendBatches[id];
    if (!b.done) {
      // Незавершённую рассылку сносим только если она явно застряла навсегда,
      // иначе Python потеряет её результат прямо посреди отправки.
      if (b.ts < stuckCutoff) delete sendBatches[id];
      continue;
    }
    if ((b.doneTs || b.ts) < doneCutoff) delete sendBatches[id];
  }
}
setInterval(cleanupBatches, 10 * 60 * 1000).unref();

function rnd(min, max) { return min + Math.random() * (max - min); }
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
function jidOf(gid) {
  const s = String(gid);
  return s.includes('@') ? s : `${s}@g.us`;
}

// Достаём текст из разных типов сообщения WhatsApp (обычный текст, подпись к фото,
// расширенный текст). Для источника заявок важен именно текст с тегом #заявка.
function extractText(message) {
  if (!message) return '';
  return (message.conversation
    || (message.extendedTextMessage && message.extendedTextMessage.text)
    || (message.imageMessage && message.imageMessage.caption)
    || (message.videoMessage && message.videoMessage.caption)
    || '').trim();
}

// ─────────────────────── АТОМАРНОЕ ХРАНИЛИЩЕ АВТОРИЗАЦИИ ────────────────────
// Штатный useMultiFileAuthState пишет ключи так: writeFile(файл, JSON) — БЕЗ
// временного файла и переименования. Если процесс убить (рестарт, сторож, kill)
// ровно в момент записи, на диске остаётся ОБРЕЗАННЫЙ JSON. При следующем старте
// сессия не читается → WhatsApp отвечает 401 loggedOut → мы стираем папку и просим
// привязать заново → телефону владельца прилетает «связано новое устройство».
// Именно так в боевом логе набралось 41 разлогинов и лавина пушей.
//
// Здесь та же логика, что в оригинале (тот же формат файлов, те же имена — старые
// сессии читаются как есть), но запись атомарная: сначала во временный файл,
// потом rename. rename в пределах одной папки атомарен — файл либо старый целый,
// либо новый целый, «половины» не бывает.
// 🔑 ЗАМКИ — НА УРОВНЕ МОДУЛЯ, а не внутри функции. Разбор 10.08 (пуши
// «Синхронизация с WhatsApp Business … завершена» раз в ~50 минут).
//
// В штатном Baileys это `const fileLocks = new Map()` в области МОДУЛЯ
// (lib/Utils/use-multi-file-auth-state.js:11) — один набор мьютексов на все
// сокеты процесса. У нас Map создавалась ВНУТРИ useAtomicAuthState, а функция
// зовётся заново на КАЖДОЕ пересоздание сокета — значит у нового сокета замки
// свои, и записи старого и нового в ОДИН И ТОТ ЖЕ файл сессии ничем не
// сериализовались. Сервер рвёт соединение каждые ~50 минут (`stream:error`
// с `<ack/>`), мы поднимаем новый сокет, оба пишут ключи вперемешку — Signal-
// состояние портится, и сразу после подключения 4–6 входящих не
// расшифровываются (`Bad MAC`, `MessageCounterError`).
//
// Дальше срабатывает механизм самой библиотеки: на ПЕРВОЙ же неудачной
// расшифровке она просит переслать сообщение у ПЕРВИЧНОГО ТЕЛЕФОНА
// (messages-recv.js:98-101 → messages-send.js:210-214, `category:'peer',
// push_priority:'high_force'` — единственное место во всей библиотеке с
// форсированным пушем). Телефон просыпается, догружает — и показывает
// владельцу «синхронизация завершена». Отсюда лавина уведомлений при нулевом
// количестве реальных перепривязок (qr_count=0, ни одного 401 в логе).
const _authLocks = new Map();

async function useAtomicAuthState(folder) {
  const { initAuthCreds, BufferJSON, proto } = baileys;
  const fsp = require('fs/promises');
  const locks = _authLocks;
  const lock = (p) => {
    const prev = locks.get(p) || Promise.resolve();
    let release;
    const next = new Promise((r) => { release = r; });
    locks.set(p, prev.then(() => next));
    return prev.then(() => release);
  };
  const fixName = (file) => String(file).replace(/\//g, '__').replace(/:/g, '-');

  const writeData = async (data, file) => {
    const filePath = path.join(folder, fixName(file));
    const release = await lock(filePath);
    try {
      const tmp = `${filePath}.tmp${process.pid}`;
      const json = JSON.stringify(data, BufferJSON.replacer);
      await fsp.writeFile(tmp, json);
      // WINDOWS: rename падает с EPERM/EBUSY, если файл-приёмник кем-то открыт
      // (антивирус, индексатор, наше же чтение). Это НЕ повод потерять креды —
      // иначе лечение было бы хуже болезни. Несколько коротких попыток, и только
      // потом честный прямой write как крайняя мера.
      let renamed = false;
      for (let i = 0; i < 5 && !renamed; i++) {
        try {
          await fsp.rename(tmp, filePath);      // ← атомарная подмена
          renamed = true;
        } catch (e) {
          if (e && (e.code === 'EPERM' || e.code === 'EBUSY' || e.code === 'EACCES')) {
            await sleep(40 * (i + 1));
          } else {
            throw e;
          }
        }
      }
      if (!renamed) {
        await fsp.writeFile(filePath, json);    // fallback: лучше записать, чем потерять
        try { await fsp.unlink(tmp); } catch (e) {}
        console.warn(`[wa auth] ${path.basename(filePath)}: rename не прошёл (файл занят) — `
          + `записал напрямую`);
      }
    } finally {
      release();
    }
  };
  const readData = async (file) => {
    const filePath = path.join(folder, fixName(file));
    const release = await lock(filePath);
    try {
      const raw = await fsp.readFile(filePath, { encoding: 'utf-8' });
      return JSON.parse(raw, BufferJSON.reviver);
    } catch (e) {
      return null;
    } finally {
      release();
    }
  };
  const removeData = async (file) => {
    const filePath = path.join(folder, fixName(file));
    const release = await lock(filePath);
    try { await fsp.unlink(filePath); } catch (e) {} finally { release(); }
  };

  await fsp.mkdir(folder, { recursive: true });
  // Подчищаем недописанные временные файлы от прошлого падения.
  try {
    for (const f of await fsp.readdir(folder)) {
      if (f.includes('.tmp')) { try { await fsp.unlink(path.join(folder, f)); } catch (e) {} }
    }
  } catch (e) {}

  const creds = (await readData('creds.json')) || initAuthCreds();
  return {
    state: {
      creds,
      keys: {
        get: async (type, ids) => {
          const data = {};
          await Promise.all(ids.map(async (id) => {
            let value = await readData(`${type}-${id}.json`);
            if (type === 'app-state-sync-key' && value) {
              value = proto.Message.AppStateSyncKeyData.fromObject(value);
            }
            data[id] = value;
          }));
          return data;
        },
        set: async (data) => {
          const tasks = [];
          for (const category in data) {
            for (const id in data[category]) {
              const value = data[category][id];
              const file = `${category}-${id}.json`;
              tasks.push(value ? writeData(value, file) : removeData(file));
            }
          }
          await Promise.all(tasks);
        },
      },
    },
    saveCreds: async () => writeData(creds, 'creds.json'),
  };
}


function resetAccount(accountId) {
  accountId = String(accountId);
  const acc = accounts[accountId];
  if (acc && acc.sock) {
    // ВАЖНО: помечаем «закрываемся» ДО end(). Иначе обработчик connection.update
    // ('close', не loggedOut) поднимал переподключение убитого сокета, и на один
    // аккаунт появлялось ДВА живых сокета — дубли сообщений и гонка авторизации.
    acc.closing = true;
    try { acc.sock.end(new Error('reset')); } catch (e) {}
    try { acc.sock.ws && acc.sock.ws.close(); } catch (e) {}
  }
  delete accounts[accountId];
}

async function ensureSocket(accountId, phone, wantPair = false, wantQr = false) {
  accountId = String(accountId);
  let acc = accounts[accountId];
  if (acc && acc.sock && acc.connected) return acc;
  // Перенос намерения привязки и счётчиков между пересозданиями сокета (ниже acc
  // создаётся заново, и без переноса флаги терялись бы).
  const prevWantPair = wantPair || (acc && acc.wantPair) || false;
  const prevWantQr = wantQr || (acc && acc.wantQr) || false;
  const prevTries = (acc && acc.reconnectTries) || 0;

  const authDir = path.join(DATA_DIR, accountId);
  fs.mkdirSync(authDir, { recursive: true });
  // Атомарное хранилище вместо штатного: см. useAtomicAuthState выше — обрезанный
  // при убийстве процесса creds.json был причиной разлогинов и пушей о новой привязке.
  const { state, saveCreds } = await useAtomicAuthState(authDir);
  const version = await getWaVersion();  // живая версия WA Web (кэш 1ч, фолбэк на вшитую)
  if (wantPair) console.log(`[wa ${accountId}] версия WA Web для привязки: ${JSON.stringify(version)}`);

  const sock = makeWASocket({
    version,
    auth: state,
    browser: Browsers.ubuntu('Chrome'),
    printQRInTerminal: false,
    syncFullHistory: false,
    // 🔔 ПУШИ НА ТЕЛЕФОН ВЛАДЕЛЬЦА. Держим false — иначе владелец перестаёт получать
    // уведомления о СВОИХ ЛИЧНЫХ сообщениях (жалоба Анара 12.08: «люди пишут, я не
    // вижу; вечером листаю вниз и охреневаю, сколько пропустил»).
    //
    // Цепочка, проверенная по исходникам Baileys 6.7.23:
    //   chats.js:861      на connection:'open' → sendPresenceUpdate(markOnlineOnConnect
    //                     ? 'available' : 'unavailable');
    //   chats.js:491      presence 'available' → ev.emit('connection.update',{isOnline:true});
    //   messages-recv:1070 по этому событию sendActiveReceipts = true;
    //   messages-recv:685-690 на КАЖДОЕ входящее уходит АКТИВНАЯ квитанция вместо
    //                     'inactive'.
    // Активная квитанция для сервера WhatsApp = «пользователь смотрит на это
    // устройство», и пуш на телефон не отправляется. Наш воркер при true становится
    // вечно открытым WhatsApp Web, который владелец не может закрыть.
    //
    // ЧЕГО ЗДЕСЬ НЕ НАДО БОЯТЬСЯ. Раньше в этом комментарии стояло, что при false
    // «WhatsApp дублирует КАЖДОЕ сообщение всех групп пушем» и потому true необходим.
    // Это была ошибка: жалоб на пуши от групповых сообщений не поступало вовсе.
    // Обе реальные жалобы были про СЛУЖЕБНЫЕ пуши самого WhatsApp, и обе вылечены
    // независимо от presence:
    //   07.08 — запрос пересылки у телефона с push_priority:'high_force' → закрыт
    //           через shouldIgnoreJid ниже;
    //   09.08 — «связано новое устройство» на каждую повторную привязку → закрыт
    //           исправлением признака «уже привязан» (см. разбор ниже по файлу).
    // Уведомления от групповых чатов — обычное состояние телефона владельца, которое
    // было и до подключения бота; если они мешают, это его настройка уведомлений на
    // устройстве, а не наш переключатель.
    //
    // ЦЕНА false: номер не светится контактам как «в сети» круглосуточно (это плюс).
    // На приём заявок не влияет: upsertMessage вызывается независимо от типа квитанции.
    markOnlineOnConnect: false,
    // Допуск «тишины» = keepAliveIntervalMs + 5000 (Socket/socket.js). При 25000 окно
    // всего 30с: один процесс держит все аккаунты, и запись креды/распаковка истории
    // легко съедали эти секунды → ЛОЖНЫЙ 408 connectionLost → лишний реконнект.
    // 30000 — дефолт библиотеки, окно 35с.
    keepAliveIntervalMs: 30000,
    // КРИТИЧНО ДЛЯ ПРИВЯЗКИ ПО КОДУ: код привязки жив, только пока жив ПОРОДИВШИЙ
    // его сокет (код завязан на его эфемерные ключи). Дефолт Baileys — 60с
    // (socket.js: `qrMs = qrTimeout || 60000`), после чего сокет закрывается с
    // DisconnectReason.timedOut (408), и показанный клиенту код умирает → в
    // приложении «не удалось связать устройство». Держим сокет 3 минуты — ровно
    // столько кабинет ждёт ввода кода (_wa_wait timeout=180).
    qrTimeout: PAIR_WINDOW_MS,
    // 📵 НЕ РАСШИФРОВЫВАТЬ ТО, ЧТО ПРОДУКТУ НЕ НУЖНО (разбор 07.08 — жалоба клиента
    // «пока телефон открыт проблем нет; закрою и поеду — начнутся пуши»).
    //
    // Механизм, который мы этим глушим (проверен по исходникам Baileys):
    // на ПЕРВОЙ же неудачной расшифровке входящего Baileys просит переслать сообщение
    // у ПЕРВИЧНОГО ТЕЛЕФОНА владельца — messages-recv.js:98-101 (комментарий там
    // буквально «request a resend via phone») и messages-recv.js:624-628. Запрос
    // уходит сообщением НА СОБСТВЕННЫЙ НОМЕР владельца с принудительным пушем:
    // messages-send.js:210-214, `category:'peer', push_priority:'high_force'` —
    // единственное место во всей библиотеке с таким приоритетом.
    // Асимметрия «открыт/закрыт» тоже в коде: messages-recv.js:734 ждёт 5 секунд и,
    // если телефон успел отдать сообщение, запрос НЕ отправляется вовсе
    // (messages-recv.js:735-738 → 'RESOLVED'). Открытый телефон отвечает быстрее 5с —
    // клиент ничего не замечает. Спящий не отвечает, и на него летит форсированный
    // пуш; сама библиотека пишет об этом «Phone possibly offline»
    // (messages-recv.js:747-751). Это ровно то, что описал клиент.
    //
    // shouldIgnoreJid отбрасывает узел ДО расшифровки (messages-recv.js:611: ack и
    // выход), поэтому по отброшенному не будет ни retry, ни запроса к телефону.
    // Продукт читает ТОЛЬКО группы (см. обработчик messages.upsert ниже — берём
    // сообщения из @g.us), поэтому личные чаты, статусы и рассылки расшифровывать
    // незачем: они дают неудачи расшифровки и пуши, не принося ничего.
    //
    // Что НЕ игнорируем ни при каких условиях: группы (наш продукт) и собственный
    // номер владельца — именно на него приходит ответ телефона на запрос пересылки,
    // и заглушив его, мы бы сломали дозагрузку пропущенных сообщений.
    shouldIgnoreJid: (jid) => {
      const s = String(jid || '');
      if (!s) return false;
      if (s.endsWith('@g.us')) return false;            // группы — ради них всё и работает
      // creds читаем ЛЕНИВО: me.lid проставляется уже ПОСЛЕ создания сокета
      // (socket.js:504), и захват значения в замыкание дал бы пустой lid навсегда.
      const me = (state && state.creds && state.creds.me) || null;
      if (!me) return false;                            // до логина не режем ничего
      const myUser = String(me.id || '').split(':')[0].split('@')[0];
      const myLid = String(me.lid || '').split(':')[0].split('@')[0];
      if (myUser && s.startsWith(myUser)) return false; // свой номер: ответы телефона
      if (myLid && s.startsWith(myLid)) return false;   // свой lid — тот же адресат
      return true;                                      // личка, статусы, каналы — мимо
    },
    logger,
  });

  // 🔴 КОРЕНЬ ЛАВИНЫ «переподключите WhatsApp» (разбор 09.08, доказан живым логом).
  // Признак «аккаунт уже привязан» НЕЛЬЗЯ брать из одного creds.registered:
  // Baileys выставляет его РОВНО В ОДНОМ месте — Socket/messages-recv.js:435, в
  // ветке привязки ПО 8-ЗНАЧНОМУ КОДУ (link_code_companion_reg / companion_finish).
  // На пути привязки ПО QR он не выставляется НИКОГДА, а initAuthCreds() (Utils/
  // auth-utils.js:184) кладёт registered:false. Значит у КАЖДОГО аккаунта, который
  // клиент привязал по QR (а мы сами рекомендуем QR как обход 405!), на диске
  // навсегда лежит registered:false — при том что аккаунт полноценно залогинен.
  //
  // Чем это било. При обрыве сокет пересоздаётся, acc собирается заново — и с
  // registered:false. Если НОВЫЙ сокет не успевал дойти до 'open' (обычный сетевой
  // таймаут 408), обработчик 'close' смотрел на acc.registered, видел false и уходил
  // в ветку «идёт привязка, но не завершена» → dormant, «авто-код НЕ шлю». Живой,
  // рабочий аккаунт с целыми кредами объявлялся мёртвым из-за одного сетевого блипа.
  // Дальше Python (_wa_health_check) видел dormant и слал владельцу «🔴 WhatsApp
  // отключился — переподключите», человек шёл привязывать заново, и телефон получал
  // системный пуш «связано новое устройство». Отсюда и лавина.
  // В логе 09.08 это видно дословно: 13:44:58 три аккаунта переподключились после
  // 428 («держался 2216с, everConnected=true» — то есть были полностью рабочими),
  // а в 13:45:28, через 30 секунд, все три разом получили 408 и легли с «привязка
  // не завершена (код не получен)». В 16:46 владельцу ушли три 🔴 подряд.
  //
  // Правильный признак привязки — creds.me.id: WhatsApp заполняет его на ОБОИХ путях
  // (и код, и QR), и он есть на диске у всех трёх пострадавших аккаунтов. registered
  // оставляем как первый вариант — для привязанных кодом он честен и появляется чуть
  // раньше me в рамках одной сессии.
  const credsPaired = !!(state.creds && (state.creds.registered
    || (state.creds.me && state.creds.me.id)));
  // Плюс память процесса: аккаунт, который в ЭТОМ запуске уже был в 'open', привязан
  // заведомо — даже если файл кред ещё не успел долететь на диск.
  const wasRegistered = credsPaired || !!(acc && (acc.registered || acc.everConnected));
  acc = accounts[accountId] = {
    sock,
    connected: false,
    registered: wasRegistered,
    // everConnected обязан ПЕРЕЖИВАТЬ пересоздание сокета: он же управляет выбором
    // потолка бэкоффа (флап против глухого обрыва). Раньше терялся при каждом
    // пересоздании, и глухой обрыв после успешной сессии считался «первой попыткой».
    everConnected: !!(acc && acc.everConnected),
    code: (acc && acc.code) || '',
    phone: phone || (acc && acc.phone) || '',
    starting: true,
    // Привязка (запрос кода) — ТОЛЬКО по явному намерению пользователя. Иначе
    // каждый авто-реконнект и самолечение просили новый код → телефону клиента
    // сыпались бесконечные пуши «введите код, чтобы связать устройство».
    wantPair: prevWantPair && !wasRegistered,
    reconnectTries: prevTries,
    pairRequested: false,
    // счётчик входящих сообщений по группам: {jid: n}. Python забирает его
    // через GET /activity (с обнулением) и складывает в БД по дням —
    // по этим числам заявки уходят в первую очередь в ЖИВЫЕ группы.
    activity: (acc && acc.activity) || {},
    // WhatsApp-ИСТОЧНИК: jid'ы чатов-источников + очередь входящих заявок,
    // которую Python забирает через /incoming (переносим при пересоздании сокета).
    sourceChats: (acc && acc.sourceChats) || new Set(),
    incoming: (acc && acc.incoming) || [],
    // Длина серии неудач подряд — для экспоненциального бэкоффа (был массив меток
    // acc.reconnects, стал счётчик: длина массива и была единственным, что от него
    // использовалось). ПЕРЕНОСИТСЯ между пересозданиями сокета, иначе серия
    // обнулялась бы на каждой попытке и бэкофф не работал бы никогда.
    streak: (acc && acc.streak) || 0,
    // openedAt СОЗНАТЕЛЬНО НЕ переносится (ловушка, ломающая всю схему): это метка
    // «когда открылся ЭТОТ сокет». Если её скопировать, то после сценария
    // «продержался 3 часа → упал → следующий сокет НЕ открылся» условие
    // stableFor >= RECONNECT_STABLE_MS окажется истинным на КАЖДОМ следующем
    // обрыве, счётчик будет обнуляться вечно — и мы вернёмся ровно к тому багу,
    // который чиним. Новый объект обязан стартовать с openedAt === undefined.
    everConnected: (acc && acc.everConnected) || false,
    // счётчик 515-перезапусков (завершение привязки). Переносим между сокетами,
    // иначе перезапуск обнулял бы его и цикл 515 крутился бы вечно.
    restarts: (acc && acc.restarts) || 0,
    // ПРИВЯЗКА ПО QR (альтернатива коду). wantQr ставится из /start (mode='qr').
    wantQr: prevWantQr && !wasRegistered,
    qr: (acc && acc.qr) || '',
    qrAt: (acc && acc.qrAt) || 0,
    qrCount: (acc && acc.qrCount) || 0,
    // Кэш ИМЁН групп {jid: subject}. Сразу после коннекта groupFetchAllParticipating
    // отдаёт группы с ПУСТЫМ subject (имена синкаются позже), и пикер показывал JID
    // вместо названия. Копим имена из событий групп + добираем метаданными в /groups.
    groupNames: (acc && acc.groupNames) || {},
  };

  // Сохранение авторизации ОБЯЗАТЕЛЬНО в try: при разлогине мы удаляем папку
  // аккаунта, а Baileys следом пытается записать в неё creds.json → ENOENT.
  // Раньше это была необработанная ошибка промиса — и ВЕСЬ воркер падал,
  // унося рабочие аккаунты (один разлогиненный номер убивал весь WhatsApp).
  // ── ДИАГНОСТИКА: почему на самом деле рвётся соединение ──────────────────────
  // Логгер Baileys у нас заглушён (pino level:'silent'), а причина обрыва приходит
  // именно в него: socket.js:508 делает logger.error({node}, 'stream errored out').
  // Поэтому в нашем логе оставался только код 500 — а это НЕ «битая сессия», а
  // дефолтная заглушка для любого нераспознанного stream:error
  // (Utils/generics.js:276: code || CODE_MAP[reason] || badSession). То есть
  // настоящую причину мы сами же и выбрасывали. Подписываемся на сырые узлы
  // напрямую: sock.ws эмитит все CB:*-события (socket.js:210-231), лишний слушатель
  // библиотеке не мешает — она смотрит только, был ли хоть один (socket.js:225-230).
  try {
    sock.ws.on('CB:stream:error', (node) => {
      const child = node && node.content && node.content[0] && node.content[0].tag;
      console.log(`[wa ${accountId}] stream:error attrs=${JSON.stringify((node && node.attrs) || {})}`
        + ` child=${child || '-'}`);
    });
    sock.ws.on('CB:failure', (node) => {
      console.log(`[wa ${accountId}] CB:failure attrs=${JSON.stringify((node && node.attrs) || {})}`);
    });
    // Сколько сообщений WhatsApp накопил, пока нас не было: прямая мера того,
    // во что обходится каждый разрыв (socket.js:547-551).
    sock.ws.on('CB:ib,,offline', (node) => {
      const ch = node && node.content && node.content[0];
      const n = (ch && ch.attrs && ch.attrs.count) || 0;
      if (Number(n) > 0) {
        console.log(`[wa ${accountId}] офлайн-очередь после подключения: ${n} сообщ.`);
      }
    });
  } catch (e) {
    console.log(`[wa ${accountId}] не удалось подписаться на диагностику: ${e && e.message}`);
  }

  sock.ev.on('creds.update', async () => {
    if (acc.closing || acc.wiped) return;
    // СТАРЫЙ СОКЕТ БОЛЬШЕ НЕ ПИШЕТ. Флаги выше взводятся только когда закрываем
    // МЫ (reset/переподключение/разлогин). При СЕРВЕРНОМ обрыве (code 500/428 —
    // а это наш основной сценарий, ~50 минут) ни один из них не ставится: мы
    // просто поднимаем новый сокет, а обработчики старого продолжают жить и
    // писать в тот же файл сессии свои, уже устаревшие ключи. Вместе с
    // per-instance замками (исправлены выше) это и портило Signal-состояние.
    // Проверка «меня уже заменили» — та же, что применяется в ветке 'close'.
    if (accounts[accountId] !== acc) return;
    try {
      await saveCreds();
    } catch (e) {
      console.error(`[wa ${accountId}] не удалось сохранить авторизацию: ${e && e.message}`);
    }
    // ЗДЕСЬ НАМЕРЕННО НЕТ ДОСЫЛА presence 'available'.
    //
    // Он тут стоял как обход бага Baileys #893 (sendPresenceUpdate молча выходит, пока
    // пуст creds.me.name, поэтому у свежепривязанного аккаунта markOnlineOnConnect не
    // срабатывает вовсе). Обход дожидался появления имени и досылал 'available' —
    // то есть добивался ровно того состояния, из-за которого владелец переставал
    // получать пуши о личных сообщениях. Убрано 12.08 вместе с markOnlineOnConnect.
    //
    // Возвращать нельзя без разбора: 'available' на любом сокете переводит
    // sendActiveReceipts в true (messages-recv.js:1070) и снова глушит телефон.
    // Если когда-нибудь понадобится статус «в сети» — делать это осознанно и только
    // для номеров, которыми человек лично не переписывается.
  });

  // Считаем входящие сообщения в группах (для рейтинга активности групп) И ловим
  // заявки, если группа помечена источником (WhatsApp-источник заявок).
  sock.ev.on('messages.upsert', (m) => {
    try {
      if (!m || m.type !== 'notify' || !Array.isArray(m.messages)) return;
      for (const msg of m.messages) {
        const jid = msg && msg.key && msg.key.remoteJid;
        if (!jid || !String(jid).endsWith('@g.us')) continue;  // только группы
        // СВОИ сообщения не считаем: наши же рассылки накручивали бы рейтинг
        // активности мёртвых групп, и отсев по активности переставал работать.
        if (msg.key.fromMe) continue;
        acc.activity[jid] = (acc.activity[jid] || 0) + 1;
        // ЛИДЫ: кто именно пишет в рабочих чатах. У WhatsApp истории нет —
        // Baileys её не отдаёт, поэтому единственный способ узнать авторов —
        // копить их в реальном времени, начиная с момента подключения.
        // В группе автор лежит в key.participant (сам jid = телефон), а
        // remoteJid — это чат. Имя приходит в pushName.
        try {
          const who = String(msg.key.participant || '');
          if (who && who.includes('@')) {
            const s = acc.senders || (acc.senders = {});
            const row = s[who] || (s[who] = { count: 0, name: '', chat: '', sample: '' });
            row.count += 1;
            if (!row.name && msg.pushName) row.name = String(msg.pushName).slice(0, 200);
            if (!row.chat) row.chat = String(jid);
            if (!row.sample) {
              const t = extractText(msg.message);
              if (t) row.sample = String(t).slice(0, 300);
            }
            // Потолок на всякий случай: чат-бомба не должна съесть память.
            if (Object.keys(s).length > 5000) delete s[Object.keys(s)[0]];
          }
        } catch (e) { /* сбор лидов не должен ломать приём сообщений */ }
        // ОТВЕТЫ НА НАШИ ЗАЯВКИ. Человек, ответивший на разосланную заявку, —
        // это единственный настоящий результат работы сервиса: всё остальное
        // (сколько чатов, сколько сообщений) говорит лишь об усилиях. Ответ в
        // WhatsApp — это quoted-сообщение, и id оригинала лежит в
        // contextInfo.stanzaId. Сопоставит его с нашей рассылкой Python: воркер
        // не знает, какие сообщения наши, и знать не должен.
        try {
          const ctx = (msg.message && (msg.message.extendedTextMessage
                    || msg.message.imageMessage || msg.message.videoMessage) || {}).contextInfo;
          const quoted = ctx && ctx.stanzaId;
          if (quoted) {
            const r = acc.replies || (acc.replies = []);
            r.push({
              chat_id: String(jid),
              reply_ref: (msg.key && msg.key.id) || '',
              quoted_ref: String(quoted),
              author_id: String(msg.key.participant || ''),
              author: String(msg.pushName || '').slice(0, 200),
              text: String(extractText(msg.message) || '').slice(0, 500),
            });
            // Очередь ограничена: Python забирает её раз в минуту, а копить
            // бесконечно нельзя — активный чат за ночь съел бы память.
            if (r.length > 1000) r.shift();
          }
        } catch (e) { /* поиск ответов не должен ломать приём сообщений */ }
        // Источник заявок: если это чат-источник — кладём текст в очередь, Python
        // заберёт его через /incoming и прогонит через разбор #заявка.
        if (acc.sourceChats && acc.sourceChats.has(String(jid))) {
          const text = extractText(msg.message);
          if (text) {
            acc.incoming.push({ chat_id: String(jid),
                                msg_id: (msg.key && msg.key.id) || '',
                                text });
            if (acc.incoming.length > 200) acc.incoming.shift();  // не копим бесконечно
          }
        }
      }
    } catch (e) { /* приём не должен ломаться на разборе */ }
  });

  // ── ИМЕНА ГРУПП: копим subject из всех источников, чтобы пикер показывал НАЗВАНИЕ,
  // а не JID. groupFetchAllParticipating сразу после коннекта отдаёт пустые имена. ──
  const _cacheName = (jid, name) => {
    if (jid && typeof name === 'string' && name.trim() && String(jid).endsWith('@g.us')) {
      acc.groupNames[String(jid)] = name.trim();
    }
  };
  sock.ev.on('groups.upsert', (grps) => {
    try { for (const g of (grps || [])) _cacheName(g.id, g.subject); } catch (e) {}
  });
  sock.ev.on('groups.update', (updates) => {
    try { for (const u of (updates || [])) if (u && u.subject) _cacheName(u.id, u.subject); } catch (e) {}
  });
  // Первичный синк истории: в чатах-группах имя лежит в поле name/subject.
  sock.ev.on('messaging-history.set', (h) => {
    try {
      for (const c of ((h && h.chats) || [])) _cacheName(c.id, c.name || c.subject);
    } catch (e) {}
  });

  sock.ev.on('connection.update', async (u) => {
    const { connection, lastDisconnect } = u;
    // QR — ВТОРОЙ способ привязки (и более надёжный: путь регистрации по коду у
    // WhatsApp периодически отдаёт 405 Connection Failure, а QR в тот же момент
    // выдаётся штатно). Строку отдаём Python, он рисует картинку в кабинете.
    // WhatsApp сам присылает НОВЫЙ qr каждые ~20с — просто держим последний.
    if (u.qr && acc.wantQr) {
      acc.qr = u.qr;
      acc.qrAt = Date.now();
      acc.qrCount = (acc.qrCount || 0) + 1;
      console.log(`[wa ${accountId}] QR получен (обновление ${acc.qrCount}) — ждём скан с телефона`);
    }
    if (connection === 'open') {
      acc.connected = true;
      acc.starting = false;
      acc.registered = true;
      acc.everConnected = true;   // реально вошёл хотя бы раз (для бэкоффа реконнектов)
      // НЕ обнуляем счётчик флапа здесь (было: acc.reconnects = []). Именно этот
      // сброс делал экспоненциальный бэкофф недостижимым при флапе — см. подробный
      // разбор в ветке 'close' ниже. Вместо сброса ставим метку времени входа:
      // решение «единичный сбой или флап» принимается в 'close' по ДЛИТЕЛЬНОСТИ
      // сессии. Метка ставится один раз на сокет и НЕ переносится на следующий.
      if (!acc.openedAt) acc.openedAt = Date.now();
      acc.restarts = 0;           // счётчик 515-перезапусков: привязка достроена
      acc.qr = '';                // QR отработал — больше не показываем
      acc.wantQr = false;
      console.log(`[wa ${accountId}] подключён`);
      // 📴 ПЕРИОДИЧЕСКОЕ «Я НЕАКТИВЕН» (разбор 12.08, вторая итерация).
      //
      // markOnlineOnConnect:false заставляет Baileys послать presence 'unavailable'
      // РОВНО ОДИН РАЗ за сокет (chats.js:861 — единственный вызов во всей
      // библиотеке; в messages-send.js presence не упоминается вовсе, отправка
      // сообщений его не обновляет). Одного раза не хватило: после правки
      // markOnlineOnConnect владелец всё равно не получил пуши на телефон.
      //
      // Эталон, с которым сравниваем, — обычный WhatsApp Web: он объявляет себя
      // неактивным ПОВТОРНО при каждой потере фокуса, а закрытие вкладки рвёт
      // сессию совсем. Наш сокет живёт сутками, сказав «я офлайн» единожды при
      // подключении — и дальше сервер про это состояние ничего не слышит.
      // Сколько presence живёт на стороне WhatsApp, по коду узнать НЕЛЬЗЯ, поэтому
      // повторяем его сами раз в минуту.
      //
      // Имя аккаунта: sendPresenceUpdate молча выходит, пока пуст creds.me.name
      // (chats.js:487-490) — и для 'unavailable' тоже, не только для 'available'.
      // У свежепривязанного аккаунта имя приходит ПОЗЖЕ 'open', поэтому таймер и
      // нужен: первая же попытка после появления имени сработает.
      if (acc.offlineTimer) { clearInterval(acc.offlineTimer); acc.offlineTimer = null; }
      const sayOffline = async (why) => {
        try {
          const me = sock.authState && sock.authState.creds && sock.authState.creds.me;
          if (!acc.connected || !me || !me.name) return;   // рано — повторим на следующем тике
          await sock.sendPresenceUpdate('unavailable');
          if (!acc.offlineLogged) {
            acc.offlineLogged = true;
            console.log(`[wa ${accountId}] presence 'unavailable' отправлен (${why}) — `
              + `телефон владельца должен получать пуши о личных сообщениях`);
          }
        } catch (e) {
          acc.offlineLogged = false;   // не вышло — скажем об этом при следующей удаче
        }
      };
      acc.offlineLogged = false;
      sayOffline('подключение');
      acc.offlineTimer = setInterval(() => sayOffline('повтор'), OFFLINE_PRESENCE_MS);
    } else if (connection === 'close') {
      acc.connected = false;
      const code = lastDisconnect && lastDisconnect.error && lastDisconnect.error.output
        && lastDisconnect.error.output.statusCode;
      const loggedOut = code === DisconnectReason.loggedOut;
      acc.lastCloseCode = code === undefined ? null : code;   // для /status и диагностики
      // Таймер «я неактивен» жил на ЭТОМ сокете — дальше он только сыпал бы ошибками
      // в мёртвый ws и мешал бы новому сокету поставить свой.
      if (acc.offlineTimer) { clearInterval(acc.offlineTimer); acc.offlineTimer = null; }
      console.log(`[wa ${accountId}] закрыт (code=${code}) loggedOut=${loggedOut}`);
      if (acc.closing || accounts[accountId] !== acc) {
        // сокет закрыли мы сами (reset/переподключение) или его уже заменил новый —
        // поднимать заново НЕЛЬЗЯ, иначе получим два живых сокета на аккаунт
        console.log(`[wa ${accountId}] закрытие штатное — реконнект не нужен`);
        return;
      }
      if (loggedOut) {
        // Разлогинен на телефоне → чистим авторизацию. ПОРЯДОК ВАЖЕН: сначала
        // помечаем аккаунт, чтобы обработчик creds.update больше не писал в папку,
        // и только потом удаляем её — иначе Baileys валится на ENOENT и роняет
        // ВЕСЬ воркер вместе с рабочими аккаунтами.
        acc.starting = false;
        acc.registered = false;
        acc.wiped = true;
        acc.wantPair = false;   // НЕ переприсоединяем и НЕ просим код автоматически
        // Разбор 07.08 (жалоба клиента: «бот пишет, что не может переподключиться»).
        // Раньше эти два флага здесь НЕ выставлялись, и /status отдавал
        // dormant:false / terminal:false. Python (manager.py _wa_health_check)
        // читал это как «аккаунт ещё сам пытается» и через 20 минут слал клиенту
        // «🟡 не может переподключиться, БОТ ПРОДОЛЖАЕТ ПРОБОВАТЬ САМ» — прямую
        // неправду: после разлогина мы сознательно не делаем ни одной попытки,
        // сессия стёрта ниже. Хуже того, это ложное жёлтое занимало общий ключ
        // уведомления на 24ч и глушило НАСТОЯЩЕЕ «нужна новая привязка».
        // dormant — «сам больше не переподключусь», terminal — «локальная сессия
        // непригодна, нужна НОВАЯ привязка, а не повтор». terminal до этой правки
        // не присваивался в worker.js вообще нигде (всегда false).
        acc.dormant = true;
        acc.terminal = true;
        try { acc.sock && acc.sock.ev && acc.sock.ev.removeAllListeners('creds.update'); } catch (e) {}
        await sleep(300);
        try { fs.rmSync(authDir, { recursive: true, force: true }); } catch (e) {}
        console.log(`[wa ${accountId}] разлогинен — авторизация очищена. Жду ЯВНОЙ повторной привязки из кабинета (авто-код НЕ шлю)`);
        return;
      }
      // 515 restartRequired — ЭТО НЕ ОШИБКА, А ОБЯЗАТЕЛЬНЫЙ ШАГ ПРИВЯЗКИ.
      // Сразу после того как человек ввёл код на телефоне, WhatsApp закрывает сокет
      // с кодом 515 и ждёт, что клиент НЕМЕДЛЕННО поднимет новый — уже с ключами,
      // которые только что записались в authDir. Официальная рекомендация Baileys
      // для 515: «reconnect immediately».
      //
      // БАГ, который это лечит («бесконечный вход»): раньше 515 после показа кода
      // попадал в ветку «привязка не завершена — ухожу в покой», реконнекта не было,
      // регистрация оставалась НЕДОСТРОЕННОЙ. Через минуту WhatsApp аннулировал
      // полусессию (401 loggedOut), мы стирали authDir — и человек по кругу видел
      // «введите код». В логе это выглядело как 515 → покой → подключён → 401.
      if (code === DisconnectReason.restartRequired) {
        acc.restarts = (acc.restarts || 0) + 1;
        if (acc.restarts <= 5) {
          acc.wantPair = false;   // новый код НЕ нужен: ключи уже сохранены
          acc.code = '';
          acc.starting = true;
          console.log(`[wa ${accountId}] 515 restartRequired — сразу пересоздаю сокет `
            + `(попытка ${acc.restarts}/5): это штатное ЗАВЕРШЕНИЕ привязки, не сбой`);
          await sleep(1000);
          if (acc.closing || accounts[accountId] !== acc) { acc.starting = false; return; }
          ensureSocket(accountId, acc.phone, false).catch(() => { acc.starting = false; });
          return;
        }
        acc.starting = false;
        acc.dormant = true;
        console.log(`[wa ${accountId}] 515 повторился ${acc.restarts} раз подряд — `
          + `останавливаюсь, нужна чистая повторная привязка из кабинета`);
        return;
      }
      // Соединение упало НЕ из-за разлогина.
      // ВТОРАЯ ЛИНИЯ ЗАЩИТЫ к правке про creds.registered (см. ensureSocket).
      // Решение «это рабочий аккаунт или недостроенная привязка» принимаем по ЛЮБОМУ
      // признаку связанности, а не по одному флагу: acc.registered (мы видели 'open'
      // на этом сокете), credsPaired (на диске лежат креды — registered или me.id),
      // everConnected (аккаунт входил в этом запуске процесса). Проверяем ИМЕННО
      // здесь, в момент обрыва, а не только при создании acc: креды могли дописаться
      // уже после того, как сокет был создан.
      // Если не выполнено НИ ОДНО — аккаунт правда никогда не был привязан, и уходить
      // в покой (ветки ниже) корректно. Без этой оговорки аккаунт без кред крутил бы
      // бесконечный реконнект вместо честного «нужна привязка».
      const paired = acc.registered || credsPaired || !!acc.everConnected;
      if (paired) {
        // 06.08 — УБРАЛ спецкейс «терминальных» кодов (badSession/connectionReplaced/
        // multideviceMismatch/forbidden → сразу dormant, ждать ручную переподвязку).
        // Причина: node_modules/@whiskeysockets/baileys/lib/Utils/generics.js,
        // getErrorCodeFromStreamError() — badSession(500) это ДЕФОЛТНЫЙ фолбэк для
        // ЛЮБОГО нераспознанного <stream:error>, а не только для реально битой
        // Signal-сессии: `+(node.attrs.code || CODE_MAP[reason] || DisconnectReason.
        // badSession)`. В наших логах code=500 сыпался пачками на РАЗНЫХ аккаунтах —
        // характер симптома совпадает с «библиотека не смогла классифицировать
        // причину», а не с «сессия реально повреждена». Мы считали это терминалом →
        // мгновенный dormant → владелец должен САМ заметить и нажать «Переподключить»
        // в кабинете — и это ЕЖЕДНЕВНО била по нескольким аккаунтам (просьба 05.08:
        // «в Арконе такого нет, почему у нас крашится»).
        // wa_sender.js Арконы (проверено построчно — она правда так живёт без сбоев)
        // НЕ различает ни один из этих кодов: `if (code === DisconnectReason.
        // loggedOut) {...} else { reconnect }` — реконнект на ВСЁ, кроме реального
        // разлогина. Повторяем эту же логику: единственный терминальный код —
        // loggedOut (обработан веткой выше, чистит authDir). Всё остальное —
        // бесконечный реконнект с бэкоффом ниже. Если сессия РЕАЛЬНО безнадёжно
        // битая, реконнект просто продолжит проваливаться (не хуже прежнего dormant
        // по факту пользы), но подавляющее большинство «500» — ложная тревога,
        // которая раньше стоила владельцу ручной переподвязки на ровном месте.
        //
        // 06.08 вечер — ЖИВОЙ ИНЦИДЕНТ после выкатки правки выше: за ~12 часов
        // бесконечный реконнект (окно 10 мин, потолок 180с) на 4 аккаунтах разом
        // дал СОТНИ попыток подключения — и WhatsApp начал слать РЕАЛЬНЫЙ 401
        // loggedOut на эти же номера (см. лог «разлогинен — авторизация очищена»
        // много раз подряд для wa=2/wa=3), а клиент сообщил «невозможно связать
        // новые устройства в самом WhatsApp» — это WhatsApp-side anti-abuse на
        // слишком частые попытки соединения с одного номера/сети, а НЕ баг в
        // классификации кодов (то по-прежнему верно: badSession и т.п. — не
        // терминал). Значит частота ретраев, не сам факт ретрая, была проблемой.
        // Бэкофф больше НЕ окно в 10 минут с потолком 180с (~20 попыток/час
        // бесконечно) — счётчик попыток теперь БЕЗ окна (копится с последнего
        // успешного подключения, сбрасывается только на 'open'), потолок поднят
        // до 30 минут: 10с→20с→40с→80с→160с→320с→640с→1280с→(дальше 30 мин).
        // Быстрое восстановление на единичный сбой сохраняется (первые попытки
        // всё ещё быстрые), но затяжной сбой утихает до ~2 попыток/час вместо
        // ~20 — WhatsApp не видит паттерн, похожий на автоматизированную атаку.
        // 07.08 — ДОРАБОТКА ТОГО ЖЕ БЭКОФФА. Замер по логу: все 49 записей
        // «переподключаюсь» имели «попытка 1» и задержку 10с. Ни одной второй
        // попытки. Причина: счётчик обнулялся в ветке 'open' (acc.reconnects = []),
        // поэтому при ФЛАПЕ (подключился → почти сразу отвалился → подключился)
        // длина массива всегда возвращалась к 1, и лестница 10→20→40… не наступала
        // НИКОГДА. Правка 06.08 (потолок 180с→30мин) при флапе была недостижима.
        // Важно: для ГЛУХОГО обрыва (сокет вообще не открывается) лестница работала
        // и работает — там обнулять нечего, счётчик переносится между сокетами.
        //
        // Теперь сброс завязан не на ФАКТ подключения, а на его ДЛИТЕЛЬНОСТЬ:
        // продержался дольше RECONNECT_STABLE_MS — это был единичный сбой, счётчик
        // обнуляем; отвалился раньше — это флап, счётчик растёт и паузы удлиняются.
        const stableFor = acc.openedAt ? Date.now() - acc.openedAt : 0;
        if (stableFor >= RECONNECT_STABLE_MS) acc.streak = 0;
        acc.streak = (acc.streak || 0) + 1;
        // ДВА РАЗНЫХ ПОТОЛКА. Для флапа (сессия поднималась — значит WhatsApp
        // доступен и нас принимает) душим мягко: потолок обязан быть СТРОГО МЕНЬШЕ
        // _WA_STUCK_SEC=20мин в manager.py, иначе честно отработавший бэкофф сам
        // породит клиенту сообщение «не в сети 20 минут» — то самое, на которое
        // жалуются. Для глухого обрыва (open не случился — WhatsApp недоступен)
        // остаётся прежний потолок 30 минут: там долгая пауза оправдана.
        // Math.min(streak-1, 12) — страховка от переполнения экспоненты.
        const cap = acc.openedAt ? RECONNECT_FLAP_MAX_MS : RECONNECT_MAX_MS;
        const delay = Math.min(RECONNECT_BASE_MS * Math.pow(2, Math.min(acc.streak - 1, 12)), cap);
        acc.starting = true;
        console.log(`[wa ${accountId}] обрыв (code=${code}), переподключаюсь через ${Math.round(delay / 1000)}с `
          + `(попытка ${acc.streak}, держался ${Math.round(stableFor / 1000)}с, everConnected=${!!acc.everConnected})`);
        await sleep(delay);
        // Проверка ПОСЛЕ сна обязательна: та, что стоит выше (перед веткой), делалась
        // до задержки и за это время устаревает. Без неё «спящий» таймер воскрешал
        // аккаунт, который за время сна успели отвязать или пересоздать, — и на один
        // account_id появлялось два живых сокета. При 10-секундной паузе окно было
        // узким, но потолок флапа теперь 5 минут, и окно выросло во столько же раз.
        if (acc.closing || accounts[accountId] !== acc) { acc.starting = false; return; }
        ensureSocket(accountId, acc.phone, false).catch(() => { acc.starting = false; });
      } else if (acc.wantPair && !acc.code && acc.reconnectTries < 3) {
        // Идёт ЯВНАЯ привязка, но соединение оборвалось ДО того как код выдан —
        // клиенту пока нечего вводить, поэтому пересоздать сокет и попробовать
        // получить код снова безопасно. Ограниченное число попыток, не цикл.
        acc.reconnectTries += 1;
        acc.starting = true;
        await sleep(4000);
        ensureSocket(accountId, acc.phone, true).catch(() => { acc.starting = false; });
      } else {
        // Код УЖЕ показан клиенту (или попытки исчерпаны). Пересоздавать сокет
        // НЕЛЬЗЯ: код завязан на эфемерные ключи ЭТОГО сокета — новый сокет
        // сгенерил бы ДРУГОЙ код, а показанный стал бы недействительным, и в
        // приложении «не удалось связать устройство». Уходим в покой; клиент
        // переподключит из кабинета и получит свежий код на свежем сокете.
        acc.starting = false;
        acc.wantPair = false;
        acc.dormant = true;
        console.log(`[wa ${accountId}] привязка не завершена (код ${acc.code ? 'был показан' : 'не получен'}) — ухожу в покой, авто-код НЕ шлю`);
      }
    }
  });

  // Запрос кода привязки — ТОЛЬКО при явном намерении (пользователь нажал «Подключить
  // WhatsApp» в кабинете) и только ОДИН раз на попытку. requestPairingCode требует уже
  // установленного соединения, поэтому пробуем несколько раз с паузой.
  // В QR-режиме код НЕ запрашиваем: у WhatsApp это разные пути регистрации, и
  // смешивать их нельзя — запрос кода посреди QR-сессии убивает показанный QR.
  if (acc.wantPair && !acc.wantQr && !acc.registered && acc.phone && !acc.pairRequested) {
    acc.pairRequested = true;
    (async () => {
      const digits = String(acc.phone).replace(/[^0-9]/g, '');
      for (let attempt = 1; attempt <= 6 && !acc.code && !acc.connected && !acc.registered; attempt++) {
        await sleep(attempt === 1 ? 2500 : 3000);
        if (acc.code || acc.connected || acc.registered) break;
        try {
          const code = await sock.requestPairingCode(digits);
          acc.code = code;
          console.log(`[wa ${accountId}] код привязки: ${code}`);
          break;
        } catch (e) {
          console.error(`[wa ${accountId}] попытка ${attempt}: не удалось получить код: ${e && e.message}`);
        }
      }
    })();
  }
  return acc;
}

// ------------------------------- HTTP API ------------------------------------
const app = express();
app.use(express.json({ limit: '2mb' }));

// Отпечаток КОДА этого файла. Нужен потому, что воркер теперь ПЕРЕЖИВАЕТ перезапуск
// Python (иначе каждый рестарт движка рвал все живые WhatsApp-сессии разом — 46 таких
// разрывов за неделю по логу, больше половины всех переподключений). Обратная сторона:
// после правки worker.js в памяти остался бы жить СТАРЫЙ код, и выкатка молча не
// применялась бы. Python сверяет этот отпечаток со своим и, если код изменился,
// просит воркер завершиться (POST /shutdown) и поднимает новый.
const CODE_VERSION = (() => {
  try {
    return require('crypto').createHash('sha1')
      .update(fs.readFileSync(__filename)).digest('hex').slice(0, 12);
  } catch (e) { return 'unknown'; }
})();

app.get('/health', (req, res) => res.json({
  ok: true, accounts: Object.keys(accounts).length, code_version: CODE_VERSION,
}));

// Корректное завершение по просьбе Python: только так его и можно попросить уйти —
// процесс больше не дочерний, terminate() по сохранённому pid недоступен новому
// экземпляру Python. Отвечаем ДО выхода, иначе вызывающий получит оборванный запрос
// и решит, что воркер не отозвался.
app.post('/shutdown', (req, res) => {
  console.log('[wa] получена команда завершения — выхожу (обновление кода воркера)');
  res.json({ ok: true });
  setTimeout(() => process.exit(0), 150);
});

app.post('/start', async (req, res) => {
  const accountId = String(req.body && req.body.account_id);
  const phone = (req.body && req.body.phone) || '';
  // pair=true — пользователь ЯВНО подключает WhatsApp (можно запросить код).
  // pair=false (по умолчанию, старт движка/самолечение) — только поднять сессию,
  // если она валидна; НИКОГДА не запрашивать код (иначе пуши-спам клиенту).
  const pair = !!(req.body && req.body.pair);
  // mode='qr' — привязка ПО QR-КОДУ вместо кода из 8 символов. Это ДРУГОЙ путь
  // регистрации у WhatsApp: когда код привязки упирается в 405 Connection Failure,
  // QR в тот же момент выдаётся штатно (проверено против живых серверов).
  const qrMode = !!(req.body && req.body.mode === 'qr');
  if (!accountId || accountId === 'undefined') return res.status(400).json({ error: 'no account_id' });
  try {
    const cur = accounts[accountId];
    // ЗАЩИТА ПОКАЗАННОГО КОДА: если идёт активная привязка и клиенту УЖЕ выдан
    // живой код — любой повторный /start (повторный клик в кабинете ИЛИ фоновое
    // самолечение с pair=false) НЕ должен сносить сокет и генерить новый код:
    // это сделало бы показанный код недействительным → «не удалось связать
    // устройство». Возвращаем тот же код, сокет живёт (qrTimeout=3мин).
    const pairingLive = cur && cur.wantPair && cur.code && !cur.connected && !cur.dormant;
    if (pairingLive && !qrMode) {
      return res.json({ registered: cur.registered, connected: cur.connected, code: cur.code });
    }
    // Живой QR тоже не сносим: WhatsApp сам обновляет его каждые ~20с, а новый
    // сокет обнулил бы уже показанную клиенту картинку.
    const qrLive = cur && cur.wantQr && cur.qr && !cur.connected && !cur.dormant;
    if (qrLive && qrMode) {
      return res.json({ registered: cur.registered, connected: cur.connected, code: '', qr: cur.qr });
    }
    // аккаунт есть, но НЕ подключён и активной привязки с живым кодом нет — сносим
    // и поднимаем заново (свежий код на свежем сокете)
    // Уже был привязан (creds.json на диске), но сейчас не в сети — проверяем ДО
    // resetAccount ниже (он не трогает диск, только in-memory сокет).
    const alreadyRegistered = cur ? !!cur.registered
      : fs.existsSync(path.join(DATA_DIR, accountId, 'creds.json'));
    // ЯВНАЯ переподвязка (клиент нажал «Переподключить» в кабинете) уже
    // привязанного, но не подключённого номера. Раньше это стирало локальную
    // сессию ТОЛЬКО для «terminal»-обрывов (badSession и т.п.) — но 06.08 эта
    // классификация убрана целиком (см. connection.update выше: badSession(500) —
    // дефолтный фолбэк Baileys для НЕРАСПОЗНАННОЙ ошибки, а не признак реально
    // битой сессии, см. node_modules/@whiskeysockets/baileys/lib/Utils/generics.js
    // getErrorCodeFromStreamError). Без стирания здесь ensureSocket прочитал бы
    // старый creds.json (wasRegistered=true) и молча погасил бы wantPair (см.
    // ensureSocket: `wantPair: prevWantPair && !wasRegistered`) — кнопка
    // «Переподключить» просто продолжала бы фоновый реконнект по кругу, ни разу
    // не выдав клиенту новый код, хотя он явно об этом попросил. Триггерим теперь
    // по самому факту «явная переподвязка уже привязанного, но не подключённого
    // номера» — не дожидаясь редкой terminal-классификации.
    const willWipe = pair && alreadyRegistered && !(cur && cur.connected);
    // 06.08 вечер: раньше стирали ТОЛЬКО у себя (fs.rmSync) — WhatsApp своей
    // стороны об этом не узнавал, и в «Связанные устройства» на телефоне клиента
    // копилась ПРИЗРАЧНАЯ запись на каждую переподвязку. sock.logout() шлёт
    // серверу настоящий remove-companion-device — просим ДО resetAccount ниже
    // (он убивает сокет, после этого logout() слать уже некому). Сокет мог уже
    // быть недостаточно жив, чтобы отправить запрос (мы тут именно потому, что
    // !connected) — тогда просто best-effort с коротким таймаутом, не блокируем
    // явную переподвязку ради этого.
    if (willWipe && cur && cur.sock && typeof cur.sock.logout === 'function') {
      try {
        await Promise.race([cur.sock.logout('переподключение из кабинета'), sleep(5000)]);
      } catch (e) {
        console.log(`[wa ${accountId}] logout() перед переподвязкой не удался `
          + `(сокет уже нежив) — стираю только локально: ${e && e.message}`);
      }
    }
    if (cur && !cur.connected) resetAccount(accountId);
    if (willWipe) {
      const authDir = path.join(DATA_DIR, accountId);
      try { fs.rmSync(authDir, { recursive: true, force: true }); } catch (e) {}
      console.log(`[wa ${accountId}] явная переподвязка уже привязанного номера — `
        + `стёр локальную сессию, прошу новый код/QR`);
    }
    const acc = await ensureSocket(accountId, phone, pair && !qrMode, qrMode);
    if (acc.connected) return res.json({ registered: true, connected: true, code: '', qr: '' });
    if (!pair && !qrMode) {
      // Только восстановление сессии (старт движка/самолечение): ждём подключения
      // недолго и кода НЕ ждём. Если сессии нет — аккаунт остаётся в покое, пуши
      // клиенту не летят.
      for (let i = 0; i < 16 && !acc.connected; i++) await sleep(500);
      return res.json({ registered: acc.registered, connected: acc.connected, code: '', qr: '' });
    }
    if (qrMode) {
      // QR приходит быстро (2-5с). Ждём до 20с и отдаём строку — картинку рисует Python.
      for (let i = 0; i < 40 && !acc.qr && !acc.connected; i++) await sleep(500);
      return res.json({ registered: acc.registered, connected: acc.connected,
                        code: '', qr: acc.qr || '' });
    }
    // Явная привязка: ждём код ~20с. РОВНО 30с ждать нельзя: у Python-клиента таймаут
    // тоже 30с — ответ не успевал дойти, клиент считал запрос упавшим, и аккаунт
    // молча оставался неподнятым после рестарта.
    for (let i = 0; i < 40 && !acc.code && !acc.connected; i++) await sleep(500);
    res.json({ registered: acc.registered, connected: acc.connected, code: acc.code || '', qr: '' });
  } catch (e) {
    console.error(`[wa ${accountId}] /start error:`, e && e.message);
    res.status(500).json({ error: e.message });
  }
});

// Назначить чаты-источники заявок для аккаунта (WhatsApp-источник). Python шлёт
// сюда jid'ы групп, откуда ловить #заявка.
app.post('/set_source', (req, res) => {
  const acc = accounts[String(req.body && req.body.account_id)];
  const ids = (req.body && req.body.chat_ids) || [];
  if (!acc) return res.status(404).json({ error: 'unknown account' });
  acc.sourceChats = new Set(ids.map((x) => jidOf(x)));
  console.log(`[wa ${acc.phone}] источников заявок: ${acc.sourceChats.size}`);
  res.json({ ok: true, count: acc.sourceChats.size });
});

// Забрать НОВЫЕ входящие заявки из чата-источника (с обнулением очереди).
app.get('/incoming', (req, res) => {
  const acc = accounts[String(req.query.account_id)];
  if (!acc) return res.json({ messages: [] });
  const out = acc.incoming || [];
  acc.incoming = [];
  res.json({ messages: out });
});

// Счётчики входящих по группам с ОБНУЛЕНИЕМ: Python забирает дельту и складывает
// в БД по дням (в памяти воркера рейтинг не хранится — переживает рестарт в БД).
app.get('/activity', (req, res) => {
  const acc = accounts[String(req.query.account_id)];
  if (!acc) return res.json({ activity: {} });
  const snapshot = acc.activity || {};
  acc.activity = {};
  res.json({ activity: snapshot });
});

// Авторы сообщений в рабочих чатах — лидогенерация. Отдаём НАКОПЛЕННОЕ и
// обнуляем (как /activity): Python складывает это в свою таблицу, поэтому
// держать в памяти воркера дальше незачем, а после рестарта копится заново.
app.get('/senders', (req, res) => {
  const acc = accounts[String(req.query.account_id)];
  if (!acc) return res.json({ senders: {} });
  const snapshot = acc.senders || {};
  acc.senders = {};
  res.json({ senders: snapshot });
});

// Ответы на наши заявки. Отдаём и сразу очищаем — Python сопоставит quoted_ref
// с тем, что мы рассылали, и посчитает отклики. Повторной выдачи быть не должно:
// иначе один ответ посчитается несколько раз.
app.get('/replies', (req, res) => {
  const acc = accounts[String(req.query.account_id)];
  if (!acc) return res.json({ replies: [] });
  const snapshot = acc.replies || [];
  acc.replies = [];
  res.json({ replies: snapshot });
});

// Реальный результат рассылки по batch_id (Python ждёт его, чтобы отметить
// недоставленные группы и отключить мёртвые чаты).
app.get('/send_status', (req, res) => {
  const b = sendBatches[String(req.query.batch_id)];
  if (!b) return res.status(404).json({ error: 'unknown batch' });
  // sent — ЧАСТИЧНЫЙ список УЖЕ отправленных на данный момент (растёт по ходу),
  // даже если done ещё false: Python опрашивает статус в цикле и обязан видеть
  // растущий список, чтобы «Отменить» могло удалить и то, что ушло ПОСЛЕ
  // последнего опроса, но ДО фактической отмены.
  res.json({ done: b.done, ok: b.ok, error: b.err, failed: b.failed, total: b.total, sent: b.sent });
});

app.get('/status', (req, res) => {
  const acc = accounts[String(req.query.account_id)];
  // Аккаунт воркеру неизвестен (процесс перезапустили — память пуста). dormant:false
  // здесь означает «я про него ничего не знаю», а НЕ «он сам пытается». Явно отдаём
  // waiting:false и streak:0, иначе Python не отличит «ждёт следующей попытки по
  // бэкоффу» от «его вообще никто не поднимал» и через 20 минут может прислать
  // клиенту предупреждение про аккаунт, которым никто не занимался.
  if (!acc) return res.json({ registered: false, connected: false, code: '', qr: '',
                               dormant: false, terminal: false,
                               streak: 0, waiting: false, last_close_code: null });
  // qr отдаём, чтобы кабинет мог ОБНОВЛЯТЬ картинку: WhatsApp перевыпускает QR
  // каждые ~20с, и показывать протухший — значит гарантировать «не сканируется».
  // dormant/terminal — Python-движку: dormant=true значит «сам не переподключится,
  // реконнект-цикл сдался»; terminal=true уточняет «локальная сессия непригодна,
  // нужна НОВАЯ привязка, а не просто повтор» (см. /start и ensureSocket).
  res.json({ registered: acc.registered, connected: acc.connected,
             code: acc.code || '', qr: acc.qr || '', qr_count: acc.qrCount || 0,
             dormant: !!acc.dormant, terminal: !!acc.terminal,
             // Диагностика для уведомлений клиенту (07.08): раньше Python знал только
             // «не в сети» и писал «не может переподключиться», не отличая «ждёт
             // следующей попытки по бэкоффу» от «завис насмерть».
             streak: acc.streak || 0,
             waiting: !!acc.starting && !acc.connected,
             last_close_code: acc.lastCloseCode === undefined ? null : acc.lastCloseCode });
});

app.get('/groups', async (req, res) => {
  const acc = accounts[String(req.query.account_id)];
  if (!acc || !acc.connected) return res.status(503).json({ error: 'not connected', groups: [] });
  try {
    const gs = await acc.sock.groupFetchAllParticipating();
    const entries = Object.values(gs);
    // Имя берём из subject, иначе из накопленного кэша событий. Кто ещё без имени —
    // добираем метаданные ПОШТУЧНО, но ПАРАЛЛЕЛЬНО пачками (иначе 80 групп × запрос =
    // пикер висит). Ограничиваем число догрузок, чтобы не долбить сервер.
    const need = [];
    for (const g of entries) {
      const cached = g.subject || acc.groupNames[g.id];
      if (cached) acc.groupNames[g.id] = cached;
      else need.push(g.id);
    }
    const MAX_FETCH = 120, BATCH = 8;
    const toFetch = need.slice(0, MAX_FETCH);
    for (let i = 0; i < toFetch.length; i += BATCH) {
      await Promise.all(toFetch.slice(i, i + BATCH).map(async (jid) => {
        try {
          const md = await acc.sock.groupMetadata(jid);
          if (md && md.subject) acc.groupNames[jid] = md.subject.trim();
        } catch (e) { /* нет доступа к метаданным — оставим пусто */ }
      }));
    }
    const groups = entries.map((g) => ({ group_id: g.id, title: acc.groupNames[g.id] || '' }));
    res.json({ groups });
  } catch (e) {
    res.status(500).json({ error: e.message, groups: [] });
  }
});

app.post('/create_group', async (req, res) => {
  const acc = accounts[String(req.body && req.body.account_id)];
  const subject = ((req.body && req.body.subject) || 'Заявки').slice(0, 100);
  if (!acc || !acc.connected) return res.status(503).json({ error: 'whatsapp offline' });
  try {
    // создаём группу; participants можно пустой — останемся одни, добавим людей позже
    const g = await acc.sock.groupCreate(subject, []);
    let invite = '';
    try {
      const code = await acc.sock.groupInviteCode(g.id);
      if (code) invite = 'https://chat.whatsapp.com/' + code;
    } catch (e) { /* ссылку добавим позже вручную */ }
    console.log(`[wa ${acc.phone}] создана группа ${g.id} "${subject}"`);
    res.json({ group_id: g.id, invite });
  } catch (e) {
    console.error(`[wa] create_group err:`, e && e.message);
    res.status(500).json({ error: e.message });
  }
});

app.post('/send', async (req, res) => {
  const acc = accounts[String(req.body && req.body.account_id)];
  const text = ((req.body && req.body.text) || '').trim();
  const groups = (req.body && req.body.group_ids) || [];
  if (!acc || !acc.connected) return res.status(503).json({ error: 'whatsapp offline', total: groups.length });
  if (!text) return res.status(400).json({ error: 'empty text' });
  if (!groups.length) return res.status(400).json({ error: 'no group_ids' });
  // Темп ЗАДАЁТ Python (manager.py) — тот же параметр, что реально применяется
  // у Telegram/MAX. РАНЬШЕ этот параметр сюда вообще не доходил (wa_adapter.py
  // его не клал в тело запроса), и воркер всегда шёл со своим фиксированным
  // SEND_DELAY_MIN/MAX_MS — независимо от того, что настроено в кабинете
  // («пачка + быстрая отправка 1-3с внутри» для WhatsApp попросту не работала;
  // разбор 15.08, живая жалоба клиента на «роботную» рассылку). Раз воркер
  // старый или Python по какой-то причине не передал — держим прежний дефолт.
  // Пол применяется ТОЛЬКО к пришедшему извне значению: собственный дефолт
  // воркера (5с) и так выше, а тесты, которым нужен мгновенный прогон, задают
  // WA_SEND_DELAY_MIN_MS/WA_SEND_DELAY_FLOOR_MS через окружение.
  const askedMin = Number.isFinite(req.body && req.body.delay_min_ms)
    ? Math.max(SEND_DELAY_FLOOR_MS, req.body.delay_min_ms) : SEND_DELAY_MIN_MS;
  const askedMax = Number.isFinite(req.body && req.body.delay_max_ms)
    ? Math.max(SEND_DELAY_FLOOR_MS, req.body.delay_max_ms) : SEND_DELAY_MAX_MS;
  const delayMinMs = askedMin;
  // max не может оказаться ниже min: иначе rnd() вернёт отрицательное число и
  // паузы не будет вовсе (setTimeout с минусом срабатывает мгновенно).
  const delayMaxMs = Math.max(askedMin, askedMax);
  // Отвечаем сразу (рассылка идёт минутами), но ЗАПОМИНАЕМ реальный результат по
  // batch_id: Python забирает его через GET /send_status. Без этого провалившиеся
  // группы были не видны, и мёртвые WhatsApp-чаты никогда не отключались.
  const batchId = `b${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  // sent: [{group_id, key}] — key нужен, чтобы потом удалить ИМЕННО эти сообщения
  // «для всех» (кнопка «Отменить рассылку» просьба 04.08). Без сохранения key
  // удалить конкретное сообщение задним числом невозможно — Baileys принимает
  // ТОЛЬКО WAMessageKey того же сообщения, не текст/группу.
  const batch = { done: false, ok: 0, err: 0, failed: [], sent: [], total: groups.length, ts: Date.now() };
  sendBatches[batchId] = batch;
  res.json({ accepted: true, total: groups.length, batch_id: batchId });
  (async () => {
    for (let i = 0; i < groups.length; i++) {
      try {
        const sentMsg = await acc.sock.sendMessage(jidOf(groups[i]), { text });
        batch.ok++;
        if (sentMsg && sentMsg.key) batch.sent.push({ group_id: String(groups[i]), key: sentMsg.key });
      } catch (e) {
        batch.err++;
        batch.failed.push(String(groups[i]));
        console.error(`[wa ${acc.phone}] send ${groups[i]} err:`, e.message);
      }
      if (i < groups.length - 1) await sleep(rnd(delayMinMs, delayMaxMs));
    }
    batch.done = true;
    batch.doneTs = Date.now();   // отсчёт часа до уборки — от ЗАВЕРШЕНИЯ, не от старта
    console.log(`[wa] рассылка завершена ok=${batch.ok} err=${batch.err} total=${batch.total}`);
  })().catch((e) => {
    batch.done = true;
    batch.doneTs = Date.now();
    console.error('bcast err:', e.message);
  });
});

// Удалить «для всех» уже отправленные сообщения (кнопка «🛑 Отменить рассылку»,
// просьба 04.08: раз уже часть ушла до отмены — хотя бы попытаться отозвать).
// items: [{group_id, key}] — key ОБЯЗАН быть ровно тем, что вернул /send для
// этого сообщения (revoke работает только по key своего же сообщения).
// WhatsApp может отклонить удаление, если истекло окно ревокации — это НЕ
// ошибка воркера, честно возвращаем per-item успех/провал, ничего не скрываем.
app.post('/delete', async (req, res) => {
  const acc = accounts[String(req.body && req.body.account_id)];
  const items = (req.body && req.body.items) || [];
  if (!acc || !acc.connected) return res.status(503).json({ error: 'whatsapp offline', deleted: 0, failed: items.length });
  let deleted = 0;
  const failedGroups = [];
  for (const item of items) {
    try {
      await acc.sock.sendMessage(item.key.remoteJid, { delete: item.key });
      deleted++;
    } catch (e) {
      failedGroups.push(item.group_id);
      console.error(`[wa ${acc.phone}] delete ${item.group_id} err:`, e.message);
    }
    await sleep(rnd(300, 800));
  }
  console.log(`[wa] удаление: успешно ${deleted} из ${items.length}`);
  res.json({ deleted, failed: items.length - deleted, failed_groups: failedGroups });
});

// ПОЛНАЯ отвязка аккаунта — и на стороне WhatsApp, и локально.
//
// Зачем (расследование 06.08 вечер): при удалении аккаунта из кабинета и при
// переносе номера в другую контору мы стирали только строку в БД и глушили
// воркер. Привязанное устройство «Google Chrome (Ubuntu)» при этом оставалось
// на телефоне владельца НАВСЕГДА. У WhatsApp лимит привязанных устройств
// (обычно 4); призраки от давно удалённых аккаунтов его выедали, WhatsApp
// начинал вышибать ЖИВЫЕ сессии (401 loggedOut), наш код просил переподвязку,
// каждая переподвязка = новое устройство = полная синхронизация = пуш
// «Синхронизация с WhatsApp Business ... завершена» владельцу. Отсюда и брался
// спам уведомлений. Теперь отвязываем по-настоящему: logout() шлёт серверу
// remove-companion-device, и место в лимите освобождается.
app.post('/unlink', async (req, res) => {
  const accountId = String((req.body && req.body.account_id) ?? '');
  if (!accountId || accountId === 'undefined' || accountId === 'null') {
    return res.status(400).json({ error: 'account_id обязателен' });
  }
  const cur = accounts[accountId];
  let loggedOut = false;
  if (cur && cur.sock && typeof cur.sock.logout === 'function') {
    try {
      // Таймаут обязателен: если сокет уже нежив, logout() может висеть вечно, а
      // отвязка не должна блокировать удаление аккаунта в кабинете. Не вышло на
      // сервере — стираем хотя бы локально (устройство останется призраком, но
      // это не хуже прежнего поведения, и мы про это честно пишем в лог).
      //
      // РАЗЛИЧАЕМ, кто выиграл гонку. Наивное `await Promise.race([logout(),
      // sleep()]); loggedOut = true` рапортует успех и при сработавшем таймауте —
      // то есть врёт владельцу «устройство снято», хотя remove-companion-device
      // до сервера не дошёл. Призрак при этом остаётся, а человек уверен, что
      // чисто, и не идёт снимать его руками — ровно так спам и возвращается.
      const outcome = await Promise.race([
        Promise.resolve(cur.sock.logout('аккаунт отключён из кабинета')).then(() => 'done'),
        sleep(5000).then(() => 'timeout'),
      ]);
      loggedOut = outcome === 'done';
      if (!loggedOut) {
        console.log(`[wa ${accountId}] logout() не ответил за 5с — сервер WhatsApp `
          + `подтверждения не дал, считаю устройство НЕснятым`);
      }
    } catch (e) {
      console.log(`[wa ${accountId}] logout() при отвязке не удался (сокет уже нежив) — `
        + `стираю только локально, устройство останется в списке телефона: ${e && e.message}`);
    }
  }
  // resetAccount глушит сокет и убирает аккаунт из памяти; порядок важен — logout
  // выше идёт по ЕЩЁ ЖИВОМУ сокету, иначе слать remove-companion-device уже нечем.
  if (cur) resetAccount(accountId);
  const authDir = path.join(DATA_DIR, accountId);
  try { fs.rmSync(authDir, { recursive: true, force: true }); } catch (e) {}
  console.log(`[wa ${accountId}] аккаунт отвязан (logout=${loggedOut}) — `
    + `сессия стёрта локально${loggedOut ? ' и устройство снято на телефоне' : ''}`);
  res.json({ ok: true, logged_out: loggedOut });
});

app.listen(PORT, '127.0.0.1', () => {
  console.log(`WA-воркер готов: http://127.0.0.1:${PORT}  (данные: ${DATA_DIR})`);
});

// Экспорт для тестов (на работу воркера не влияет): атомарное хранилище
// авторизации проверяется отдельно — от его целостности зависит, не попросит ли
// WhatsApp перепривязать устройство (а каждая перепривязка = пуш владельцу).
//
// __test_* — хуки для проверки уборщика батчей: без них тест не может состарить
// запись, не прождав реальный час. Уборка живой рассылки — не теория: 17.08 она
// приводила к ложному «Доставлено 0 из N» и повторной рассылке в сотни групп.
module.exports = {
  useAtomicAuthState,
  __test_forceAge(batchId, ageMs) {
    const b = sendBatches[batchId];
    if (b) {
      b.ts = Date.now() - ageMs;
      if (b.doneTs) b.doneTs = Date.now() - ageMs;
    }
  },
  __test_cleanup() { cleanupBatches(); },
};
