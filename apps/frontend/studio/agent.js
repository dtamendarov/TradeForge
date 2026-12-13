// Fixed local response. The message text never becomes an executable command.
function demoAnswer(message, m, v) {
  const source = active(m);
  const reply = {
    ...message,
    id: crypto.randomUUID(),
    requestId: message.id,
    at: Date.now(),
    role: "assistant",
    changes: [],
  };
  if (/логику|алгоритм|код|услови|добавь/i.test(message.text)) {
    return { ...reply, text: "Изменение логики требует отдельного поручения.", copy: true };
  }
  if (
    !/^уменьши шаг покупки до 0[.,]3%[.]? стоп оставь прежним[.]?$/i.test(message.text) ||
    v.parameters.step == null
  ) {
    return {
      ...reply,
      text: "Демо-агент поддерживает пример «Уменьши шаг покупки до 0,3%. Стоп оставь прежним».",
    };
  }
  return {
    ...reply,
    text: "Предлагаю изменить шаг покупки.",
    note:
      (v.parameters.stop != null
        ? "Стоп остаётся " + inputValue({ type: "percent" }, v.parameters.stop) + "%. "
        : "") +
      (source
        ? "Версия v" + source.version + " продолжает работать."
        : "Проверка и запуск выполняются отдельно."),
    changes: [{ key: "step", previous: v.parameters.step, next: "0.3" }],
  };
}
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
function chatFor(s, mid) {
  if (!s.chats.has(mid)) s.chats.set(mid, { messages: [], input: "", waiting: false });
  return s.chats.get(mid);
}
function conversation(s, c) {
  const { m, v } = c;
  const title = s.demo ? "Демо-агент" : "Агент";
  const heading = `<div class="row heading">${ib("side", "back", "Назад", "mobile-only")}<h2>${title}</h2><i></i>${m ? `<span class="chatContext">${esc(m.ticker)} · v${v.version}</span>` : ""}${ib("side", "panel", "Свернуть", "desktop")}</div>`;
  if (!m) return heading + '<p class="pad muted">Откройте поручение для обсуждения.</p>';
  const chat = chatFor(s, m.id);
  const history = chat.messages
    .map((msg) => {
      const reason = msg.changes?.length && !msg.done && !msg.applying ? validateProposal(msg, m) : "";
      const changes = (msg.changes || [])
        .map((change) => {
          const p = m.parameter_schema.find((x) => x.key === change.key);
          return p
            ? `<div class="proposal"><strong>${esc(p.name)}</strong> ${esc(show(p, change.previous))} → ${esc(show(p, change.next))}</div>`
            : "";
        })
        .join("");
      return `<article data-id="${msg.id}" class="${msg.role}">
  <div class="bubble">${esc(msg.text)}${changes}<small>v${msg.number} · ${time(s, msg.at).slice(0, 5)}</small></div>
  ${msg.note ? `<p class="muted">${esc(msg.note)}</p>` : ""}
  ${msg.copy ? btn("chat-copy", "Создать копию", "box write") : ""}
  ${
    msg.done
      ? `<p class="receipt">${esc(msg.done)}</p>`
      : reason
        ? `<p class="error">${esc(reason)}</p>`
        : changes && s.demo
          ? `<div class="row wrap">${btn("apply", msg.target ? "Повторить сохранение" : "Применить к черновику", "box apply write", msg.applying ? "data-busy disabled" : "")}${btn("reject", "Отклонить", "", msg.applying ? "data-busy disabled" : "")}</div>`
          : ""
  }
  </article>`;
    })
    .join("");
  return (
    heading +
    `<div class="chatAccount">${esc(accountName(m.account_id))} · ${esc(m.account_id)}</div>
 <div id="chat" class="scroll">${!s.demo ? '<h3>Агент не подключён</h3><p class="muted">Ручное управление доступно. Включите «Демо-агент» в настройках для учебного примера.</p>' : !history ? '<h3>Изменение параметров</h3><p class="muted">Демо-агент отвечает по учебному шаблону без LLM. Попробуйте пример.</p>' + btn("example", "Уменьши шаг покупки до 0,3%. Стоп оставь прежним", "example") : ""}
 ${history}${chat.waiting ? "<p>Готовлю предложение…</p>" : ""}</div>
 <div class="composer"><textarea rows="2" name="message" aria-label="Сообщение агенту" placeholder="Сообщение агенту…" ${!s.demo ? "disabled" : ""}>${esc(chat.input)}</textarea>
 ${btn("send", icon("send"), "primary icon", 'aria-label="Отправить" title="Отправить (Enter)" ' + (!s.demo || chat.waiting ? "disabled" : ""))}</div>`
  );
}
