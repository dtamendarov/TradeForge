function compareDecimal(a, b) {
  const [x, y] = [a, b].map((n) => String(n).split("."));
  const digits = Math.max(x[1]?.length || 0, y[1]?.length || 0);
  const integer = ([whole, part = ""]) => BigInt(whole + part.padEnd(digits, "0"));
  return integer(x) - integer(y);
}
function validateProposal(reply, m) {
  const stale = "Данные изменились. Сравните предложение заново";
  const v = version(m, reply.vid);
  if (!v || reply.mid !== m.id || reply.account !== m.account_id || reply.revision !== m.revision)
    return stale;
  const keys = new Set();
  for (const { key, previous, next } of reply.changes) {
    const p = m.parameter_schema.find((item) => item.key === key);
    if (!p || keys.has(key)) return "Неизвестный или повторяющийся параметр. Предложение отклонено.";
    keys.add(key);
    if (typeof previous !== typeof v.parameters[key] || !equal(p, previous, v.parameters[key]))
      return stale;
    const valid = decimal(p)
      ? typeof next === "string" && /^-?\d+(\.\d+)?$/.test(next)
      : p.type === "integer"
        ? Number.isSafeInteger(next)
        : p.type === "enum"
          ? p.options.includes(next)
          : typeof next === "boolean";
    if (
      !valid ||
      (p.minimum != null && compareDecimal(next, p.minimum) < 0n) ||
      (p.maximum != null && compareDecimal(next, p.maximum) > 0n)
    )
      return "Значение вне схемы. Предложение отклонено.";
  }
  return "";
}

const examples = [
  "Показать мои поручения",
  "Создать поручение по шаблону",
  "Объяснить параметры версии",
];
const exampleChange = "Уменьши шаг покупки до 0,3%. Стоп оставь прежним";
const versionLabel = (v) => `v${v.version} · ${statuses[v.status]}`;
const contextLabel = (m, v) =>
  m && v ? `${m.ticker} · ${m.name} · ${versionLabel(v)}` : "Общий чат по счёту";
const firstLine = (chat) => chat.messages[0]?.text.split("\n")[0] || "Новый диалог";
const accountCards = (s, account) => s.cards.filter((x) => x.account_id === account);
const openButton = (m, v) =>
  btn("open-result", "Открыть в студии", "box", `data-mid="${m.id}" data-vid="${v.id}"`);
function project(s, account) {
  const template = s.settings.template;
  return {
    name: template.name,
    description: template.description,
    account_id: account,
    instrument_id: s.settings.instruments[0],
    fields: Object.fromEntries(template.parameter_schema.map((p) => [p.key, inputValue(p, p.default)])),
    errors: {},
  };
}
function snapshot(s, m, v) {
  return {
    status: v.status,
    at: s.last,
    events: (s.events[m.id] || [])
      .filter((e) => e.version_id === v.id)
      .slice(-4)
      .reverse(),
  };
}
function demoAnswer(s, message, m, v) {
  const text = message.text;
  const reply = {
    ...message,
    id: crypto.randomUUID(),
    requestId: message.id,
    at: Date.now(),
    role: "assistant",
    changes: [],
    text: "",
  };
  if (!s.online) return { ...reply, text: "Нет связи с сервером. Обновите данные и повторите запрос." };
  if (/показать мои поручения|список поручений|мои поручения/i.test(text)) {
    const list = accountCards(s, message.account).map((x) => ({
      id: x.id,
      name: x.name,
      ticker: x.ticker,
      versions: x.versions.map((a) => ({ id: a.id, status: a.status, version: a.version })),
      preferred: preferred(x).id,
    }));
    return {
      ...reply,
      list,
      text: list.length
        ? "Поручения на счёте «" + accountName(message.account) + "»"
        : "Поручений пока нет.",
    };
  }
  if (/созда(ть|й).*поруч|созда(ть|й).*demo|наращивание позиции/i.test(text))
    return { ...reply, text: "Проект поручения", project: project(s, message.account) };
  if (!m || !v) return { ...reply, choose: true, text: "Выберите поручение и версию для обсуждения." };
  if (/логику|алгоритм|код|услови|добавь/i.test(text))
    return {
      ...reply,
      text: "Для изменения логики создайте отдельное поручение по шаблону. Исходный код останется прежним.",
      offer: true,
    };
  const actual = linked(s, message);
  if (!actual.v) return { ...reply, text: "Версия больше недоступна. Обновите контекст." };
  if (/состояни|статус|событи/i.test(text))
    return { ...reply, text: "Состояние версии", snapshot: snapshot(s, actual.m, actual.v) };
  if (/объясни|параметры версии/i.test(text))
    return {
      ...reply,
      text: "Параметры версии",
      explanation: m.parameter_schema.map((p) => ({
        name: p.name,
        value: show(p, v.parameters[p.key]),
        description:
          p.key === "step"
            ? "Рост цены от последней покупки до следующего уровня."
            : p.key === "stop"
              ? "Отступ от максимума цены закрытия."
              : p.required
                ? "Обязательное значение"
                : "Необязательное значение",
      })),
    };
  if (
    /^уменьши шаг покупки до 0[.,]3%[.]? стоп оставь прежним[.]?$/i.test(text) &&
    v.parameters.step != null
  ) {
    const running = active(m);
    return {
      ...reply,
      text: "Предлагаю изменить шаг покупки.",
      schema: m.parameter_schema,
      previous: v.parameters,
      changes: [{ key: "step", previous: v.parameters.step, next: "0.3" }],
      note:
        (v.parameters.stop != null
          ? "Стоп остаётся " + inputValue({ type: "percent" }, v.parameters.stop) + "%. "
          : "") +
        (running
          ? "Версия v" + running.version + " продолжает работать."
          : "Проверка и запуск выполняются отдельно."),
    };
  }
  return {
    ...reply,
    text: "В демо-режиме доступны список, создание по шаблону, параметры, состояние и пример изменения шага. Команды исполнения доступны в Студии.",
    help: true,
  };
}
function historyPanel(s, chat) {
  const threads = s.dialogs
    .history()
    .filter((x) => firstLine(x).toLowerCase().includes(s.chatSearch.toLowerCase()));
  return `<nav class="dialog-nav nav">
 <div class="row heading">${btn("new-chat", icon("plus") + "Новый диалог", "primary")}${ib("tree", "close", "Закрыть историю", "small-screen")}</div>
 <div class="search">${icon("search")}<input aria-label="Поиск диалогов" placeholder="Поиск диалогов" name="chatSearch" value="${esc(s.chatSearch)}"></div>
 <div class="scroll" id="threads"><h4>История диалогов</h4>
 ${
   threads
     .map((x) => {
       const { m } = linked(s, x);
       return btn(
         "thread",
         icon("chat") +
           `<span>${esc(firstLine(x))}<small>${m ? esc(m.ticker + " · " + m.name) : "По счёту"}</small></span>`,
         "thread " + (chat.id === x.id ? "chosen" : ""),
         `data-id="${x.id}" title="${esc(firstLine(x))}"`,
       );
     })
     .join("") ||
   `<p class="muted pad">${s.chatSearch ? "Ничего не найдено" : "Здесь появятся ваши диалоги"}</p>`
 }</div>
 <div class="navfoot">${btn("tools", icon("tools") + "Инструменты")}${btn("settings", icon("settings") + "Настройки")}</div></nav>`;
}
function comparisonTable(msg, expanded = false) {
  const changed = new Map(msg.changes.map((x) => [x.key, x]));
  const rows = msg.schema.filter((p) => expanded || changed.has(p.key));
  return `<div class="deltas"><div class="deltaHead"><span>Параметр</span><span>Было</span><span>Стало</span></div>
 ${rows
   .map((p) => {
     const x = changed.get(p.key);
     return `<div class="${x ? "changed" : ""}"><span>${esc(p.name)}<small class="error">${esc(msg.issues?.[p.key])}</small></span><code><small>Было</small>${esc(show(p, msg.previous[p.key]))}</code><code><small>Стало</small>${esc(show(p, x ? x.next : msg.previous[p.key]))}</code></div>`;
   })
   .join("")}</div>`;
}
function resultBody(s, msg) {
  const { m, v } = linked(s, msg);
  if (msg.task) {
    const t = msg.task,
      r = t.result,
      live = msg.id === s.dialogs.current().active;
    let html = agentReport(t);
    if (r.object) {
      const attrs = 'data-mid="' + r.object.mandate_id + '" data-vid="' + r.object.version_id + '"';
      html += btn("open-result", "Открыть в Студии", "box", attrs);
      if (!r.object.empty && ["DRAFT", "READY"].includes(r.object.status)) {
        html +=
          btn("open-result", "Посмотреть код", "box", attrs + ' data-section="Код"') +
          btn("open-result", "Изменить параметры", "box", attrs);
        if (r.object.status === "READY") html += btn("agent-start", "Подготовить запуск", "box", attrs);
      }
    }
    if (r.source)
      html += "<details><summary>Непроверенный код</summary><pre>" + esc(r.source) + "</pre></details>";
    if (!live) return html;
    if (t.stage === "WAITING_PLAN_APPROVAL")
      html +=
        btn("agent-approve", "Согласовать логику", "primary") + btn("agent-edit", "Изменить", "box");
    if (t.stage === "WAITING_CONFIRMATION")
      html += btn(
        "agent-confirm",
        { start: "Запустить", replace: "Заменить", cancel: "Отменить поручение" }[r.card.action],
        "primary",
      );
    return (
      html +
      btn("agent-stop", t.stage.startsWith("WAITING") ? "Отказаться" : "Остановить генерацию", "box")
    );
  }
  const enabled = s.demo && !msg.busy && !msg.done;
  const open = m && v ? openButton(m, v) : "";
  const actions = (html) => `<div class="row wrap result-actions">${html}</div>`;
  const reject = btn("reject", "Отклонить", "secondary");
  const suggest = btn("suggest", "Создать поручение по шаблону", "box");
  let html = "";
  if (msg.list) {
    html =
      msg.list
        .map(
          (item) => `<div class="list-item"><strong>${esc(item.ticker)} · ${esc(item.name)}</strong>
   <div class="row wrap">${item.versions.map((x) => tag(x, x.id === item.preferred)).join("")}</div>
   ${actions(btn("discuss", "Обсудить", "box", `data-mid="${item.id}" data-vid="${item.preferred}"`) + openButton(item, { id: item.preferred }))}</div>`,
        )
        .join("") || suggest;
  } else if (msg.project) {
    const x = msg.project;
    html =
      `<h3>${esc(x.name)}</h3><small>Шаблон · ${esc(s.settings.template.name)}</small><p>${esc(x.description)}</p>` +
      facts(
        { account: accountName(x.account_id), instrument: x.instrument_id },
        { account: "Счёт", instrument: "Инструмент" },
      ) +
      s.settings.template.parameter_schema
        .map(
          (p) =>
            `<div class="row fact"><span>${esc(p.name)}${p.required ? " *" : ""}</span><i></i><code>${esc(show(p, parse(p, x.fields[p.key])))}</code></div>`,
        )
        .join("") +
      (enabled
        ? actions(
            (msg.uncertain ? "" : btn("edit-project", "Изменить", "box")) +
              btn("save-project", "Сохранить черновик", "apply box write") +
              reject,
          )
        : "");
  } else if (msg.changes.length) {
    const problem = !msg.done && m && !msg.busy ? validateProposal(msg, m) : "";
    html =
      comparisonTable(msg) +
      `<p class="muted">${esc(msg.note)}</p>` +
      (problem
        ? `<p class="error">${esc(problem)}</p>` +
          (v
            ? `<details><summary>Сравнить с сервером</summary>${comparison(m, v, { parameters: { ...msg.previous, ...Object.fromEntries(msg.changes.map((x) => [x.key, x.next])) } })}</details>`
            : "")
        : "") +
      actions(
        (enabled && !problem && m
          ? btn(
              "apply",
              msg.target ? "Повторить сохранение" : "Применить к черновику",
              "box apply write",
            ) + reject
          : "") +
          (s.agent ? btn("detail", "Подробнее", "box") : "") +
          (!msg.saved ? open : ""),
      );
  } else if (msg.snapshot) {
    const snap = msg.snapshot;
    html =
      `<p>${statuses[snap.status]} · Обновлено ${time(s, snap.at, true)}</p>` +
      snap.events
        .map(
          (e) =>
            `<div class="fact">${time(s, e.timestamp)} · ${esc(operations[e.operation] || e.operation)} · ${esc(statuses[e.after] || e.result)}</div>`,
        )
        .join("") +
      actions(btn("update-state", "Обновить", "box") + open);
  } else if (msg.explanation) {
    html =
      msg.explanation
        .map((p) => `<p><b>${esc(p.name)} · ${esc(p.value)}</b><br>${esc(p.description)}</p>`)
        .join("") + actions(btn("example", "Изменить шаг", "box") + open);
  } else if (msg.choose) html = btn("context", "Выбрать поручение и версию", "box");
  else if (msg.offer) html = btn("suggest", "Создать отдельное поручение", "box");
  else if (msg.help) html = btn("example", "Пример изменения шага", "box");
  if (msg.error) html += `<p class="error">${esc(msg.error)}</p>`;
  if (msg.done) html += `<p class="receipt">${esc(msg.done)}</p>`;
  if (msg.saved) html += actions(openButton({ id: msg.saved.mid }, { id: msg.saved.vid }));
  return html;
}
function conversation(s, chat) {
  const { m, v } = linked(s, chat);
  const label = chat.instrument?.label || contextLabel(m, v);
  const status = s.remote
    ? "TradeForge Agent · Подключён"
    : s.demo
      ? "Демо-агент"
      : "Агент не подключён";
  const header = s.agent
    ? `<div class="conversation-heading row"><div><h2 title="${esc(firstLine(chat))}">${esc(firstLine(chat))}</h2><small>${esc(label)}</small></div><i></i><span class="availability">${status}</span></div>`
    : `<div class="row heading">${ib("side", "back", "Назад к редактору", "mobile-only")}<h2>Агент</h2><i></i>${ib("new-chat", "plus", "Новый диалог", "box")}${ib("expand-agent", "expand", "Развернуть в Агенте", "box")}${ib("side", "panel", "Свернуть", "desktop box")}</div>
 <div class="chatAccount">${status} · ${esc(accountName(s.account))}</div>`;
  const tabs = s.debug
    ? `<div class="row strip debug-tabs">${btn("chat-view","Чат",chat.inspect ? "tab" : "tab on")}${btn("debug-view","Отладка",chat.inspect ? "tab on" : "tab")}<i></i>${btn("admin-logout","Выключить отладку","box")}</div>`
    : "";
  if (s.debug && chat.inspect) return header + tabs + debugPanel(chat);
  const history = chat.messages
    .map(
      (msg) => `<article data-id="${msg.id}" class="${msg.role}">
 ${msg.role === "assistant" ? '<div class="avatar" role="img" aria-label="Агент">' + logo + "</div>" : ""}
 <div class="bubble">${msg.label ? `<small class="source">${esc(msg.label)}</small>` : ""}<div class="plain">${esc(msg.text)}</div>${msg.role === "assistant" ? resultBody(s, msg) : ""}<small class="stamp">${time(s, msg.at).slice(0, 5)}</small></div>
 </article>`,
    )
    .join("");
  const welcome = s.broker?.connected
    ? ""
    : `<div class="welcome">${logo}<h1>Чем помочь?</h1><p>Выберите пример или напишите сообщение</p><div class="examples">${examples.map((x, i) => btn("prompt", icon(["menu", "plus", "chat"][i]) + x, "box")).join("")}</div></div>`;
  const disabled = s.broker?.connected
    ? `<div class="not-connected"><h3>Агент не подключён</h3><p>Агент временно недоступен. Управление поручениями доступно в Студии.</p></div>`
    : `<div class="not-connected"><h3>Агент не подключён</h3><p>Агент временно недоступен. Управление поручениями доступно в Студии. Для учебного диалога включите демо-агента в настройках.</p>${btn("settings", icon("settings") + "Перейти в настройки", "box")}</div>`;
  return (
    header + tabs +
    `<div id="chat" class="scroll" data-chat="${chat.id}"><div class="feed">${history || welcome}${chat.waiting && !chat.active ? '<p class="pending">Готовлю ответ…</p>' : ""}${s.demo || s.remote ? "" : disabled}</div></div>
 ${chat.unread ? btn("latest", icon("down") + "Новые ответы", "latest box") : ""}
 <div class="composer"><div class="entrybar">
 <textarea rows="2" name="message" aria-label="Сообщение агенту" placeholder="Сообщение агенту…" ${s.demo || s.remote ? "" : "disabled"}>${esc(chat.input)}</textarea>
 <div class="row">${btn("context", icon("link") + `<span>${esc(label)}</span>`, "scope", `title="${esc(label)}" aria-label="Выбрать контекст"`)}<i></i>
 ${btn("send", icon("send"), "primary icon", 'aria-label="Отправить" title="Отправить (Enter)" ' + ((!s.demo && !s.remote) || chat.waiting || !chat.input.trim() || !s.online ? "disabled" : ""))}</div></div></div>`
  );
}
function agentPage(s, chat) {
  const msg = chat.messages.find((x) => x.id === s.detail);
  return (
    historyPanel(s, chat) +
    `<main class="conversation">${conversation(s, chat)}</main>` +
    (msg
      ? `<aside class="right detail"><div class="heading row"><h2>Сравнение</h2><i></i>${ib("dismiss-detail", "close", "Закрыть сравнение", "box")}</div><div class="scroll pad"><p>${esc(msg.label)}</p>${comparisonTable(msg, true)}<p>${esc(msg.note)}</p></div></aside>`
      : "")
  );
}

const taskStages = {
  INTAKE: "Разбираю запрос",
  WAITING_INPUT: "Нужно уточнение",
  PLANNING: "Готовлю план",
  WAITING_PLAN_APPROVAL: "Согласуйте план",
  GENERATING: "Создаю класс",
  VALIDATING: "Проверяю код",
  TESTING: "Проверяю в Mock",
  REPAIRING: "Исправляю код",
  SAVING: "Сохраняю",
  DONE: "Готово",
  CANCELLED: "Остановлено",
  BLOCKED: "Выполнение заблокировано",
  FAILED: "Ошибка",
  WAITING_CONFIRMATION: "Требуется подтверждение",
  MODIFYING: "Сравниваю параметры",
  PROPOSING: "Готовлю подтверждение",
  EXPLAINING: "Проверяю факты",
};
function taskDetails(r) {
  if (r.object?.empty) return "";
  const labels = {
    instrument: "Инструмент",
    entry: "Вход",
    actions: "Действия",
    repetition: "Повторение",
    exit_rule: "Выход",
    position_scope: "Позиция",
    parameters: "Параметры",
    subscriptions: "Подписки",
    timers: "Таймеры",
    examples: "Примеры",
    environment: "Среда",
    account: "Счёт",
    ticker: "Инструмент",
    name: "Поручение",
    version: "Версия",
    source: "Останавливаемая версия",
    warning: "Важно",
    orders: "Заявки",
    status: "Статус",
    old: "Было",
    new: "Стало",
    detail: "Диагностика",
    code: "Код",
    action: "Действие",
    start: "Запуск",
    replace: "Замена",
    cancel: "Отмена",
    lots: "Лоты",
    minimum_amount: "Минимальная сумма",
  };
  function describe(x) {
    if (x === null || x === undefined) return "";
    if (Array.isArray(x)) return x.map(describe).join(", ") || "нет";
    if (typeof x !== "object") return labels[x] || statuses[x] || String(x);
    return Object.entries(x)
      .filter(
        ([k, v]) =>
          v != null &&
          ![
            "id",
            "mid",
            "vid",
            "mandate_id",
            "version_id",
            "revision",
            "fingerprint",
            "kind",
            "message",
            "fields",
          ].includes(k),
      )
      .map(([k, v]) => (labels[k] || k) + " · " + describe(v))
      .join("\n");
  }
  return describe(r.kind === "PLAN" ? r : r.card || r.diagnostic || r.diff || r.object);
}

function agentReport(task) {
  const r = task.report;
  if (!r) return "";
  const number = (n) => n.toLocaleString("ru-RU");
  const seconds = (ms) => number(ms / 1000) + " с";
  const limits = { requests: "Запросы", tools: "Инструменты", tokens: "Токены", time: "Время" };
  const outcomes = {
    EMPTY_DRAFT: "Пустой черновик",
    ROUTE: "Выбран маршрут",
    CLARIFY: "Запрошено уточнение",
    CANDIDATE: "Получен код",
    PLAN: "Подготовлен план",
    ANSWER: "Получен ответ",
    ACTION_PROPOSAL: "Предложено действие",
    PARAMETER_CHANGE: "Предложены изменения",
    BLOCKED: "Выполнение заблокировано",
    UNSUPPORTED: "Операция недоступна",
  };
  const modelCalls = r.steps.flatMap((step) => step.tools).filter((t) => t.origin === "model").length;
  const rows = r.steps.map((step) => {
    const details = [
      step.outcome && (outcomes[step.outcome] || step.outcome),
      step.http.length && step.http.map((n) => (n ? "HTTP " + n : "Ошибка соединения")).join(", "),
      step.input != null && `Токены · вход ${number(step.input)} · выход ${number(step.output)}`,
      ...step.tools.map((t) => (t.origin === "model" ? "Модель" : "Backend") + " · " + t.name),
      step.code,
    ].filter(Boolean);
    return `<li><div class="row"><b>${esc(taskStages[step.stage] || step.stage)}</b><i></i>${seconds(step.ms)}</div>
      ${details.map((x) => `<div>${esc(x)}</div>`).join("")}</li>`;
  });
  const enabled = Object.entries(r.limits).filter(([, value]) => value);
  const ceiling = enabled.length
    ? "Лимиты задачи · " + enabled.map(([k, v]) => limits[k] + " " + number(v) + (k === "time" ? " с" : "")).join(" · ")
    : "Суммарные лимиты задачи отключены";
  return `<details class="agent-report">
    <summary>Отчёт агента · ${seconds(r.ms)}</summary>
    <div>${esc(r.model)} · ${esc(taskStages[task.stage] || task.stage)}</div>
    <div>Запросов к модели · ${r.requests} · Исправлений · ${task.fixes}</div>
    <div>Вызовы инструментов · модель ${modelCalls} · Backend ${r.tools - modelCalls}</div>
    <div>Токены · ${r.partial && !r.tokens ? "нет данных" : number(r.tokens) + (r.partial ? " (неполные данные)" : "")}</div>
    <div>${esc(ceiling)}</div>
    ${r.limit ? `<strong>Достигнут лимит · ${esc(limits[r.limit])}</strong>` : ""}
    <ol>${rows.join("")}</ol>
    <small>Время обработки без ожидания вашего ответа</small>
  </details>`;
}

function debugPanel(chat) {
  const tasks = new Map();
  for (const msg of chat.messages) {
    if (msg.task?.report) tasks.set(msg.task.task_id, msg.task);
  }
  const cards = [...tasks.values()].reverse().map((task) => {
    const report = task.report;
    const block = (key, title, value) =>
      `<details data-step="${esc(task.task_id)}-${key}"><summary>${esc(title)}</summary><pre>${esc(typeof value === "string" ? value : JSON.stringify(value, null, 2))}</pre></details>`;
    const config = task.debug_config ? block("config", "Активная конфигурация агента", task.debug_config) : "";
    const steps = report.steps.map((step, index) => {
      const events = (task.debug || []).filter((item) => item.step === index + 1);
      const requests = (task.debug_requests || []).filter((item) => item.step === index + 1);
      const sent = requests.map((req) => {
        const key = "request-" + req.attempt;
        const system = req.system.map((x) => typeof x === "string" ? x : JSON.stringify(x, null, 2)).join("\n\n");
        return `<section><b>Запрос № ${req.attempt}</b>
          ${block(key + "-settings", "Параметры запроса", req.settings)}
          ${block(key + "-system", "Системный промпт", system || "Не передан")}
          ${block(key + "-tools", "Инструменты · tools (" + req.tools.length + ")", req.tools)}
          ${req.response ? block(key + "-response", "Исходный ответ модели", req.response) : ""}
        </section>`;
      }).join("");
      let answer = 0;
      const responses = events.map((item, n) => {
        if (item.expected) answer++;
        const stream = requests.some((req) => req.settings.stream);
        const raw = item.expected && !requests.some((req) => req.response)
          ? block("response-" + index + "-" + n, stream ? "Ответ модели · собран из потока" : "Ответ модели",
              {content: item.content ?? null, tool_calls: item.tool_calls || []})
          : "";
        const issues = [item.error, ...(item.validation || [])].filter(Boolean);
        return `<section>
          ${item.expected ? `<b>Ответ ${answer} · ${esc(item.expected)}</b><small>finish_reason · ${esc(item.finish)}</small>` : ""}
          ${item.calls?.length ? `<p>Запрошены инструменты · ${esc(item.calls.join(", "))}</p>` : ""}
          ${raw}
          ${!item.expected && item.content ? `<pre>${esc(item.content)}</pre>` : ""}
          ${issues.map((x) => `<div class="error">${esc(x)}</div>`).join("")}
        </section>`;
      }).join("");
      const meta = [
        ...step.http.map((n) => n ? "HTTP " + n : "Ошибка соединения"),
        step.input != null && `Токены · вход ${step.input} · выход ${step.output}`,
        ...step.tools.map((t) => (t.origin === "model" ? "Модель" : "Backend") + " · " + t.name),
        step.outcome, step.code,
      ].filter(Boolean);
      return `<details data-step="${esc(task.task_id)}-${index}">
        <summary>${index + 1}. ${esc(taskStages[step.stage] || step.stage)} · ${step.ms} мс ${step.code ? " · " + esc(step.code) : ""}</summary>
        ${meta.map((x) => `<small>${esc(x)}</small>`).join("")}
        ${sent}
        ${responses || (!meta.length ? "<small>Нет дополнительных данных</small>" : "")}
      </details>`;
    }).join("");
    return `<div class="trace"><b>${esc(report.model)} · ${esc(taskStages[task.stage] || task.stage)}</b>
      <small>Запросов · ${report.requests}　Исправлений · ${task.fixes}　${report.ms} мс</small>
      ${config}
      ${steps}${task.debug?.length >= 100 ? "<small>Показаны первые 100 событий</small>" : ""}</div>`;
  });
  return `<div class="scroll" id="debug-feed"><div class="feed">
    ${cards.join("") || "<p>Отправьте сообщение во вкладке «Чат». Здесь появятся этапы обработки и ответы модели.</p>"}
    </div></div>`;
}
