const esc = (x) =>
  String(x ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
const paths = {
  moon: "M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10Z",
  sun: "M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
  expand: "M14 4h6v6M20 4l-7 7M10 20H4v-6m0 6 7-7",
  chat: "M21 11a9 8 0 0 1-12 8l-6 2 2-5A9 8 0 1 1 21 11Z",
  link: "M10 14a5 5 0 0 0 7 0l3-3a5 5 0 1 0-7-7l-2 2M14 10a5 5 0 0 0-7 0l-3 3a5 5 0 1 0 7 7l2-2",
  plus: "M12 4v16M4 12h16",
  down: "M6 9l6 6 6-6",
  right: "M9 6l6 6-6 6",
  up: "M6 15l6-6 6 6",
  search: "M16 16l5 5 M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0",
  filter: "M2 4h20l-8 9v7l-4-2v-5z",
  close: "M6 6l12 12M18 6L6 18",
  menu: "M3 6h18M3 12h18M3 18h18",
  more: "M5 12h.2M12 12h.2M19 12h.2",
  panel: "M3 4h18v16H3z M15 4v16",
  refresh: "M20 11a8 8 0 1 0-2 7M20 4v7h-7",
  tools: "M4 18V9M10 18V4M16 18v-6M22 18V7",
  settings:
    "M10 3h4l.7 2.4 2 .9 2.2-1.1 2 3.5-1.8 1.7v3.2l1.8 1.7-2 3.5-2.2-1.1-2 .9L14 21h-4l-.7-2.4-2-.9-2.2 1.1-2-3.5 1.8-1.7v-3.2L3.1 8.7l2-3.5 2.2 1.1 2-.9z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0",
  copy: "M9 9h11v12H9z M5 16H3V3h11v2",
  check: "M4 12l5 5L20 6",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  send: "M3 3l18 9-18 9 3-9zM6 12h14",
  back: "M20 12H4l6-6m-6 6 6 6",
};
const icon = (k) =>
  '<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="' +
  (k === "more" ? 3.8 : 1.75) +
  '" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' +
  paths[k] +
  '"/></svg>';
const logo = "<!--TF-->";
const btn = (action, text, cls = "", attrs = "") =>
  `<button type="button" class="${cls}" data-act="${action}" ${attrs}>${text}</button>`;
const ib = (act, k, title, cls = "") =>
  btn(act, icon(k), "icon " + cls, `aria-label="${title}" title="${title}"`);
const options = (items, selected) =>
  items
    .map(
      ([id, text]) =>
        `<option value="${esc(id)}" ${id === selected ? "selected" : ""}>${esc(text)}</option>`,
    )
    .join("");
const choice = (name, label, items, selected) =>
  `<select name="${name}" aria-label="${label}">${options(items, selected)}</select>`;

let brokerNames = {};
const environment = (b) => (b.sandbox ? "Песочница" : "Реальный счёт");
const orderStates = {
  NEW: "Выставлена",
  PARTIALLY_FILLED: "Частично исполнена",
  FILLED: "Исполнена",
  UNKNOWN: "Результат уточняется",
  CANCEL_PENDING: "Запрошена отмена",
  CANCELLED: "Отменена",
  REJECTED: "Отклонена",
};
function rub(value) {
  if (value == null) return "Нет оценки";
  const [whole, fraction] = String(value).split(".");
  if (!/^-?\d+$/.test(whole)) return String(value) + " ₽";
  const rest = fraction?.replace(/0+$/, "");
  return BigInt(whole).toLocaleString("ru-RU") + (rest ? "," + rest : "") + " ₽";
}
function summaryBuy(p) {
  return `<div class="brokerCard"><strong>${p.side === "SELL" ? "Продажа" : "Покупка"} · ${p.order_type || "LIMIT"} · ${p.lots} лот. × ${p.lot_size} = ${p.units} акций</strong>
 ${p.order_type === "MARKET" ? `<p>Цена исполнения заранее неизвестна</p><p>Ориентир на ${esc(p.quoted_at)} · ${esc(rub(p.estimated_price))}</p>` : ""}
 ${p.side === "SELL" ? `<p>Доступно ${p.available_units ?? "—"} шт. Могут быть проданы акции, приобретённые вне TradeForge.</p>` : ""}
 ${facts({ ...(p.order_type === "MARKET" ? {} : { "За акцию": rub(p.limit_price) }), "Без комиссии": rub(p.cost), Комиссия: rub(p.commission), Доступно: p.available == null ? "Проверьте счёт" : rub(p.available) }, {})}</div>`;
}
function balanceView(s, x) {
  if (!x) return '<p class="muted">Данные счёта ещё не получены</p>';
  return `<div class="brokerCard"><strong>Доступно · ${esc(rub(x.available))}</strong>
 <div>${esc(x.positions.map((p) => p.ticker + " · " + p.units + " шт.").join(", ") || "Нет позиций в акциях")}</div>
 <small>Данные счёта · ${time(s, x.at, true)}</small></div>`;
}
function observation(s, v) {
  const o = v.execution;
  if (!o?.status) return "";
  return `<div class="brokerCard"><strong>Заявка · ${orderStates[o.status]}${o.uncertain ? " · Результат уточняется" : ""}</strong>
 <span>Исполнено · ${o.filled_lots} из ${o.preview.lots} лот.　${o.status === "CANCELLED" ? "Отменено" : "Осталось"} · ${o.remaining_lots}</span>
 <small>Сверка · ${time(s, o.checked_at, true)}　Наблюдение · ${v.observing ? "активно" : "остановлено"}</small>
 ${v.status === "INTERRUPTED" && v.observing && !o.uncertain ? "<strong>Алгоритм остановлен. Заявка остаётся у брокера и может исполниться</strong>" : ""}
 ${v.interrupted_at ? `<small>${esc(reasons[v.interruption_reason])} · ${time(s, v.interrupted_at, true)}</small>` : ""}</div>`;
}
function ordersView(s, m) {
  const chain = m.versions
    .flatMap((v) =>
      (v.order_chain || []).map(
        (o) => `<div>
  <strong>v${v.version} · ${esc(o.side)} ${esc(o.stop_type || o.order_type)} · ${esc(orderStates[o.status] || o.status)}</strong>
  <div>${esc(o.stop_id || o.order_id)} · № ${esc(o.external_id || "—")}</div>
  ${o.replaces ? `<div>Вместо ${esc(o.replaces)}</div>` : ""}
  <div>Лотов · ${o.lots} · ${o.stop_id ? `Стоп ≤ ${esc(rub(o.stop_price))} · ${o.expires_at ? time(s, o.expires_at, true) : "До отмены"} · Дочерняя № ${esc(o.child_external_id || "—")}` : `Исполнено · ${o.filled_lots} · Осталось · ${o.lots - o.filled_lots}`}</div>
  ${o.limit_price ? `<div>Лимит · ${esc(rub(o.limit_price))}</div>` : ""}
  ${o.trades.map((t) => `<div>Сделка · ${time(s, t.executed_at, true)} · ${t.units} шт. × ${esc(rub(t.price))}</div>`).join("")}
  <small>${time(s, o.updated_at, true)} · ${esc(o.reason || "")}</small></div>`,
      ),
    )
    .join("");
  if (chain) return `<div id="orders" class="scroll pad">${chain}</div>`;

  const rows = m.versions.filter((v) => v.execution?.status).reverse();
  return `<div id="orders" class="scroll pad">${
    rows
      .map((v) => {
        const o = v.execution;
        return `<div><strong>v${v.version} · ${esc(m.ticker)} · ${orderStates[o.status]}</strong>
 <div>Команда · ${esc(o.command_status || "—")} · ${esc(m.side)} ${esc(m.order_type)}</div>
 <div>Средняя цена · ${esc(rub(o.average_price))} · Комиссия · ${esc(rub(o.commission))}</div>
 <div>Лотов · ${o.preview.lots}　Исполнено · ${o.filled_lots}　${o.status === "CANCELLED" ? "Отменено" : "Осталось"} · ${o.remaining_lots ?? "—"}</div>
 ${(o.trades || []).map((t) => `<div>Сделка · ${time(s, t.at, true)} · ${esc(t.lots)} лот. × ${esc(rub(t.price))}</div>`).join("")}
 <small>Отправка · ${time(s, o.created_at)}　Сверка · ${time(s, o.checked_at, true)}</small>
 ${v.message ? '<div class="error">' + esc(v.message) + "</div>" : ""}</div>`;
      })
      .join("") || "Заявок пока нет"
  }${balanceView(s, s.broker.snapshots[m.account_id])}</div>`;
}

const accountName = (id) =>
  Object.hasOwn(brokerNames, id)
    ? (brokerNames[id] || "Счёт") + " · •••" + id.slice(-3)
    : id === "demo-account-01"
      ? "Основной"
      : id === "demo-account-02"
        ? "Второй"
        : id;
const accounts = (s) =>
  (s.broker?.connected && !s.account
    ? [["", s.settings.accounts.length ? "Выберите счёт" : "Нет доступных счетов"]]
    : []
  ).concat(
    [...new Set([...s.settings.accounts, ...s.cards.map((m) => m.account_id)])].map((id) => [
      id,
      (s.broker?.connected ? environment(s.broker) + " · " : "") + accountName(id),
    ]),
  );
const time = (s, x, date = false) =>
  x
    ? new Date(x).toLocaleString("ru-RU", {
        timeZone: s.tz,
        timeStyle: "medium",
        ...(date ? { dateStyle: "short" } : {}),
      })
    : "—";
const dot = (status) => `<span class="dot ${status}"></span>`;
const tag = (v, selected = false) =>
  `<span class="tag ${v.status} ${selected ? "selected" : ""}">${dot(v.status)}v${v.version} · ${statuses[v.status]}</span>`;
const title = (m) => esc(m.ticker + " · " + m.name + " · " + m.id);
const details = (obj) =>
  `<details><summary>Технические детали</summary><pre>${esc(JSON.stringify(obj, null, 2))}</pre></details>`;
function tree(s) {
  const list = s.cards.filter(
    (m) =>
      m.account_id === s.account &&
      (m.ticker + " " + m.name).toLowerCase().includes(s.search.trim().toLowerCase()),
  );
  return `<div class="row heading"><h2>Поручения</h2><i></i>${ib("create", "plus", "Новое поручение", "box write")}${ib("filter", "filter", "Фильтр", "box " + (s.filter ? "on" : ""))}${ib("tree", "close", "Закрыть дерево", "small-screen")}</div>
 <div class="search">${icon("search")}<input name="search" placeholder="Поиск поручений" aria-label="Поиск поручений" value="${esc(s.search)}"></div>
 ${s.filters ? choice("filter", "Группа", [["", "Все группы"], ...groupNames.map((x) => [x, x])], s.filter) : ""}
 <div class="scroll" id="nodes">${groupNames
   .map((name, i) => {
     if (s.filter && s.filter !== name) return "";
     const cards = list.filter((m) => group(m) === i);
     return (
       btn(
         "group",
         icon(s.closed.has(i) ? "right" : "down") + name + " <span>(" + cards.length + ")</span>",
         "group",
         `data-i="${i}" aria-expanded="${!s.closed.has(i)}"`,
       ) +
       (s.closed.has(i)
         ? ""
         : cards
             .map((m) => {
               const v = preferred(m),
                 expanded = s.expanded.has(m.id);
               return (
                 `<div class="node ${s.mid === m.id ? "picked" : ""}">
 ${ib("expand", expanded ? "down" : "right", expanded ? "Свернуть версии" : "Показать версии")}
 ${btn("open", `<b>${dot(v.status)}${esc(m.ticker)} ${active(m) ? "<small>v" + v.version + "</small>" : ""}</b><span>${m.executor === "python" && !m.script ? esc(m.id.slice(0, 8)) + " · " : ""}${esc(m.name)}</span>`, "parent", `data-mid="${m.id}" title="${title(m)}"`)}
 </div>` +
                 (expanded
                   ? `<div class="branches">${[...m.versions]
                       .reverse()
                       .map((x) =>
                         btn(
                           "version",
                           `v${x.version} ${dot(x.status)} ${statuses[x.status]}`,
                           "branch " +
                             (s.mid === m.id && s.tabs.get(m.id)?.vid === x.id ? "current" : ""),
                           `data-mid="${m.id}" data-vid="${x.id}"`,
                         ),
                       )
                       .join("")}</div>`
                   : "")
               );
             })
             .join(""))
     );
   })
   .join(
     "",
   )}${list.length ? "" : '<p class="muted pad">' + (s.search ? "Ничего не найдено" : "Поручений пока нет") + "</p>"}</div>
 <div class="navfoot">${btn("tools", icon("tools") + "Инструменты")}${btn("settings", icon("settings") + "Настройки")}</div>`;
}
function tabs(s) {
  return [...s.tabs]
    .map(([id, t]) => {
      const m = s.cards.find((x) => x.id === id);
      if (!m || m.account_id !== s.account) return "";
      const same = s.cards.some(
        (x) => x.id !== id && x.ticker === m.ticker && x.account_id === m.account_id,
      );
      return `<div class="tab ${s.mid === id ? "on" : ""}" data-mid="${id}" title="${title(m)}">${btn("tab", esc(m.ticker) + (same ? " · " + id.slice(0, 4) : "") + (t.buffer?.dirty ? " *" : ""))}${ib("close", "close", "Закрыть вкладку " + esc(m.ticker))}</div>`;
    })
    .join("");
}
function switcher(items, current, action) {
  return items
    .map((x) => btn(action, x, current === x ? "on" : "", `aria-pressed="${current === x}"`))
    .join("");
}
function code(text) {
  return (
    '<div class="row"><b>Python</b><i></i>' +
    btn("clipboard", icon("copy") + "Копировать", "box") +
    '</div><pre class="code">' +
    text
      .split("\n")
      .map((line) => {
        const parts =
          line.match(
            /#.*|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\b(?:if|for|in|def|from|return|import|else|while|class|True|False|None|and|or)\b|\b\d+(?:\.\d+)?\b|./gu,
          ) || [];
        return (
          "<code>" +
          parts
            .map((x) =>
              x.startsWith("#")
                ? "<em>" + esc(x) + "</em>"
                : x.length > 1 || /\d/.test(x)
                  ? "<b>" + esc(x) + "</b>"
                  : esc(x),
            )
            .join("") +
          "</code>"
        );
      })
      .join("") +
    "</pre>"
  );
}
function comparison(m, left, right) {
  return `<div class="compare">${m.parameter_schema
    .map((p) => {
      const x = left.parameters[p.key],
        y = right.parameters[p.key];
      return `<div class="${equal(p, x, y) ? "" : "changed"}"><span>${esc(p.name)}</span><code>Было ${esc(show(p, x))}</code><code>Стало ${esc(show(p, y))}</code></div>`;
    })
    .join("")}</div>`;
}
function diagnostics(m, v) {
  const failure = v.runtime_info?.failure;
  const check = m.check;
  const alert = failure ? `<div class="error"><b>Ошибка исполнения · ${esc(failure.handler)}${failure.line ? ", строка " + esc(failure.line) : ""}</b><p>${esc(failure.error_type)} · ${esc(failure.error_message)}</p>${failure.code_excerpt ? `<pre>${esc(failure.code_excerpt)}</pre>` : ""}${failure.sdk_response ? `<p>SDK · ${esc(failure.sdk_response.status)} · ${esc(failure.sdk_response.error)}</p>` : ""}</div>` : "";
  if (!check) return alert;
  return alert + `<details data-check="${esc(m.id)}-${esc(m.revision)}" ${check.ok ? "" : "open"}><summary>Проверка кода · ошибок ${esc(check.errors)} · предупреждений ${esc(check.warnings)}</summary>
    ${check.items.map((item) => `<p class="${item.level === "error" ? "error" : "muted"}"><b>${esc(item.rule)} · строка ${esc(item.line)}</b> · ${esc(item.message)} ${esc(item.hint)}</p>`).join("")}</details>`;
}

function content(s, c) {
  const { m, t, v } = c;
  if (t.section === "Код") return diagnostics(m,v) + code(m.script);
  if (t.section === "Состояние")
    return !v.started_at
      ? "Состояние появится после запуска версии."
      : `<h3>${v.finished_at ? "Последний снимок" : "Состояние версии"}</h3><p>${esc(v.phase)}</p>` +
          facts(v.state, s.settings.labels);
  if (t.section === "Версии") {
    const pair = t.pair.map((id) => version(m, id));
    return `<div class="row"><b>История версий</b><i></i>${btn("history", "Ревизии", "box")}${btn("new", "Создать версию", "box write")}</div>
 <p class="muted">Отметьте две версии для сравнения</p>${[...m.versions]
   .reverse()
   .map(
     (
       x,
     ) => `<div class="row history"><input type="checkbox" aria-label="Сравнить v${x.version}" name="pair" value="${x.id}" ${pair.includes(x) ? "checked" : ""}>
 ${btn("version", tag(x, x.id === v.id) + `<span>${esc(x.change_description)}<small>Начало · ${time(s, x.started_at, true)}　 Конец · ${time(s, x.finished_at, true)} ${esc(reasons[x.finish_reason])}</small></span>`, "", `data-mid="${m.id}" data-vid="${x.id}"`)}</div>`,
   )
   .join("")}
 ${pair.length === 2 ? "<h3>v" + pair[0].version + " → v" + pair[1].version + "</h3>" + comparison(m, ...pair) : ""}`;
  }
  const structured = m.algorithm === s.settings.template.algorithm;
  return `<div class="algorithm"><h3>Описание алгоритма</h3>${
    structured
      ? m.algorithm
          .split("\n")
          .map(
            (x, i) =>
              `<div class="step"><b>${i + 1}</b><div><strong>${["Вход", "Повторная покупка", "Плавающий стоп", "Выход"][i]}</strong><p>${esc(x)}</p></div></div>`,
          )
          .join("")
      : `<p class="plain">${esc(m.algorithm)}</p>`
  }
 <details><summary>Исходная инструкция</summary><p class="plain">${esc(m.instruction)}</p></details></div>`;
}
function facts(obj, labels) {
  return Object.entries(obj)
    .map(
      ([k, x]) =>
        `<div class="row fact"><span>${esc(labels[k] || k)}</span><i></i><code>${esc(x)}</code></div>`,
    )
    .join("");
}
function field(p, b, read) {
  const x = b.fields[p.key] ?? "",
    attr = `data-field="${esc(p.key)}" aria-label="${esc(p.name)}" ${p.required ? 'aria-required="true" placeholder="Заполните"' : ""} ${read ? "disabled" : ""}`;
  if (p.type === "enum" || p.type === "boolean") {
    const items =
      p.type === "boolean"
        ? [
            ["true", "Да"],
            ["false", "Нет"],
          ]
        : p.options.map((v) => [v, v]);
    return `<select ${attr}>${options([["", "—"], ...items], x)}</select>`;
  }
  return `<div class="entry"><input ${attr} inputmode="decimal" value="${esc(x)}"><span>${esc(p.unit)}</span></div>`;
}
function parameters(s, c) {
  const { m, v, b, base } = c,
    read = !editable(v);
  let count = 0;
  const rows = m.parameter_schema
    .map((p) => {
      const x = parse(p, b.fields[p.key]),
        before = (base || v).parameters[p.key],
        changed = !read && !equal(p, x, before);
      if (changed) count++;
      const limit = [
        p.minimum != null ? "от " + inputValue(p, p.minimum) : "",
        p.maximum != null ? "до " + inputValue(p, p.maximum) : "",
      ]
        .filter(Boolean)
        .join(" ");
      return `<div class="parameter ${c.t.marked?.includes(p.key) ? "targeted" : ""} ${changed ? "changed" : ""}"><div class="paramname">${esc(p.name)}${p.required ? " *" : ""}${changed ? `<small class="change-label">Изменено${base ? "" : " · было " + esc(show(p, before))}</small>` : ""}<small>${esc(limit + (limit ? " " + p.unit : ""))}</small></div>
 ${base ? `<span class="before"><span>Было </span>${esc(show(p, before))}</span>` : ""}
 <div class="after">${base ? "<span>Стало</span>" : ""}${field(p, b, read)}<small class="error">${esc(b.errors[p.key] || v.issues[p.key])}</small></div></div>`;
    })
    .join("");
  const header = `<div class="paramHead"><span>Параметр</span>${base ? `<span>v${base.version} · ${active(m)?.id === base.id ? "Активная" : statuses[base.status]}</span>` : ""}<span>v${v.version} · ${statuses[v.status]}</span></div>`;
  const missing = m.parameter_schema.filter((p) => p.required && !String(b.fields[p.key] ?? "").trim());
  const hint = v.status === "READY" ? "Версия доступна только для чтения. Запуск требует подтверждения." : !read && v.generation_info?.validation
    ? missing.length
      ? "Заполните обязательные поля перед проверкой. Черновик можно сохранить сейчас."
      : b.dirty || v.status === "DRAFT"
        ? "При проверке версия пройдёт симуляцию с текущими значениями."
        : "Проверка пройдена. Запуск требует подтверждения."
    : "";
  return `<div class="scroll fields" id="fields">${hint ? `<p class="muted">${hint}</p>` : ""}${header}${rows || "Нет объявленных параметров"}${base && count ? `<p class="muted">${count === 1 ? "Изменён 1 параметр" : "Изменено параметров · " + count}</p>` : ""}
 ${
   m.executor === "python"
     ? `<h3>Python · ${esc(statuses[v.status])}</h3>
 <p>Запуск · ${time(s, v.started_at, true)} · Очередь · ${v.runtime_info.queue ?? "—"} · Источники · ${esc(v.runtime_info.sources === "READY" ? "Доступны" : v.runtime_info.sources ? "Данные недоступны" : "—")}</p>
 <p>Последняя сверка · ${time(s, v.runtime_info.last_good, true)}</p><p>Обработка · ${time(s, v.runtime_info.last, true)} · ${esc(v.runtime_info.handler || "—")} · № ${v.runtime_info.sequence ?? 0}</p>
 <pre>${esc(JSON.stringify({ Состояние: v.state, Таймеры: v.runtime_info.timers || v.runtime_info.spec?.timers, Расписание: v.runtime_info.spec?.schedules, Подписки: v.runtime_info.spec?.subscriptions || m.subscription_schema }, null, 2))}</pre>`
     : ""
 }
 ${diagnostics(m,v)}${observation(s, v)}${v.execution?.preview && !b.dirty && v.status === "READY" ? summaryBuy(v.execution.preview) : ""}${v.message ? esc(v.message) : ""}${v.finished_at ? `<p>${esc(reasons[v.finish_reason] || v.finish_reason || "")} · ${time(s, v.finished_at, true)}</p>` : ""}
 ${b.dirty && b.revision !== m.revision ? btn("stale", "Данные изменились. Сравнить", "box") : ""}</div><div class="commands">${actions(c)}</div>`;
}
function actions({ m, v, b, a }) {
  if (m.versions.some((x) => x.snapshot_schema !== undefined && x.snapshot_schema !== 1))
    return "Несовместимая схема состояния. Доступен только просмотр.";
  if (
    m.executor === "python" &&
    ["INTERRUPTED", "FAILED"].includes(v.status) &&
    m.versions.some((x) =>
      x.order_chain?.some(
        (o) => !["CANCELLED", "FILLED", "REJECTED", "EXPIRED", "TRIGGERED"].includes(o.status),
      ),
    )
  )
    return btn("cancel", "Отменить свои заявки", "danger write");
  if (v.status === "INTERRUPTED") {
    const o = v.execution;
    return (
      btn("new", "Создать версию", "primary write") +
      (v.observing ? btn("reconcile", "Повторить сверку", "box write") : "") +
      (v.observing &&
      !o.uncertain &&
      !o.cancel_requested &&
      ["NEW", "PARTIALLY_FILLED"].includes(o.status)
        ? btn("cancel", "Отменить заявку", "danger write")
        : "")
    );
  }
  if (v.observing && v.execution?.uncertain) return btn("reconcile", "Повторить сверку", "box write");

  if (editable(v) || v.status === "READY") {
    const check = editable(v);
    if (!check && m.template_id && v.blocked_reason) return esc(v.blocked_reason);
    if (!check && a && m.template_id) return "Дождитесь исполнения или отмены заявки";
    return (
      (check && b.dirty ? btn("save", "Сохранить", "box write") : "") +
      btn(
        check ? "validate" : "start",
        check ? "Проверить версию" : a ? "Перевести в работу" : "Запустить",
        "primary write",
      )
    );
  }
  if (v.status === "STARTING") return btn("refresh", "Обновить статус", "box");
  if (v.status === "CANCELLING")
    return v.message && !m.template_id
      ? btn("cancel", "Повторить запрос", "danger write")
      : "Ожидание остановки";
  return (
    btn("new", icon("plus") + "Создать версию", "primary write") +
    (v.status === "RUNNING" ? btn("cancel", "Отменить исполнение", "danger write") : "")
  );
}
function journal(s, { m, t, v }) {
  const log = t.log === "Журнал",
    zone = s.tz === "UTC" ? "UTC" : "МСК";
  const rows = (s.events[m.id] || []).filter((e) => !t.only || e.version_id === v.id);
  return `<div class="row strip">${switcher(["Журнал", "Заявки"], t.log, "log")}<i></i>${!s.compact && log ? btn("only", t.only ? "Только v" + v.version : "Все версии", "box") : ""}${ib("compact", s.compact ? "up" : "down", s.compact ? "Развернуть журнал" : "Свернуть журнал")}</div>
 ${
   s.compact
     ? ""
     : !log
       ? m.template_id || m.executor === "python"
         ? ordersView(s, m)
         : '<p class="muted pad">Данные о заявках недоступны</p>'
       : `<div class="scroll" id="events"><div class="event labels"><span>Время · ${zone}</span><span>Версия</span><span>Действие</span><span>Результат</span></div>
 ${rows
   .slice()
   .reverse()
   .map((e) =>
     btn(
       "event",
       `<time>${time(s, e.timestamp)}</time><span>v${version(m, e.version_id)?.version || "—"}</span><span>${esc(operations[e.operation] || e.operation)}</span><span>${esc(e.error_message ? [e.handler, e.line, e.error_message].filter(Boolean).join(" · ") : reasons[e.reason] || e.reason || statuses[e.after] || e.result)}</span>`,
       "event",
       `data-id="${e.id}"`,
     ),
   )
   .join("")}</div>`
 }`;
}
