"use strict";
const app = window.Telegram?.WebApp;
app?.ready();
app?.expand();
const $ = (id) => document.getElementById(id);
const labels = {pending:"Ожидает оплаты",paid:"Оплачен",refund_pending:"Ожидает подтверждения возврата",refunded:"Возвращён"};
const kinds = {receipt:"Поступление",refund:"Возврат",expense:"Расход"};
let tab = "summary", cursor = null, detailId = null, expenseDetailId = null, generation = 0;
const money = (value) => new Intl.NumberFormat("ru-RU", {style:"currency",currency:"RUB",maximumFractionDigits:2}).format(value / 100);
const dateTime = (value) => new Intl.DateTimeFormat("ru-RU", {timeZone:"Europe/Moscow",dateStyle:"short",timeStyle:"short"}).format(new Date(value));
const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const today = new Intl.DateTimeFormat("sv-SE", {timeZone:"Europe/Moscow",year:"numeric",month:"2-digit",day:"2-digit"}).format(new Date());
$("start").value = today.slice(0, 8) + "01";
$("end").value = today;
let appliedPeriod = {start:$("start").value,end:$("end").value};

async function api(path, options = {}) {
  if (!app?.initData) throw {status:401,code:"unauthorized"};
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(),15000);
  try {
    const response = await fetch(path, {...options,signal:controller.signal,headers:{Authorization:"tma " + app.initData,"Content-Type":"application/json"},cache:"no-store"});
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw {status:response.status,code:body.error,message:body.message};
    }
    return await response.json();
  } finally {
    clearTimeout(timeout);
  }
}
function errorMessage(error) {
  if (error.status === 401) return error.code === "expired"
    ? "Срок авторизации истёк. Закройте кабинет и откройте его заново кнопкой в боте."
    : "Откройте финансовый кабинет кнопкой в личном чате бота. Авторизация Telegram не подтверждена.";
  if (error.status === 403) return "Доступ разрешён только менеджеру. Проверьте аккаунт Telegram и откройте кабинет из бота.";
  if (error.status === 400) return "Проверьте период: нужны две даты, начало не позже окончания.";
  if (error.status === 404) return "Заказ не найден. Обновите список заказов.";
  return "Не удалось загрузить данные. Проверьте соединение и нажмите «Обновить».";
}
function row(title, value) { return `<div class="row"><span>${title}</span><strong>${money(value)}</strong></div>`; }
function saleNotice(order) {
  if (order.sale_state === "payment_conflict") {
    const reason = order.sale_reason === "legacy_no_reservation" ? "Старый счёт без резерва." : "Подтверждение оплаты получено после освобождения или срока резерва.";
    return `<p class="notice">Конфликт оплаты. ${order.payment_status === "refunded" ? "Полный возврат подтверждён." : "Резерв закончился, оформляется возврат."} Продажа не принята.</p><p class="muted">${reason} Себестоимость не признана. Возврат не добавляет товар на склад.</p>`;
  }
  return {accepted:'<p>Продажа подтверждена.</p>',legacy_closed:'<p class="notice">Старый счёт закрыт. Покупателю нужно новое оформление с резервом.</p>',expired:'<p class="notice">Резерв закончился.</p>',cancelled:'<p class="notice">Заказ отменён. Резерв освобождён.</p>'}[order.sale_state] || "";
}
const releaseReasons = {expired:"Истёк срок",customer_cancelled:"Отмена покупателем",manager_cancelled:"Отмена менеджером"};
function cancelControls(order) {
  return order.payment_status === "pending" && order.sale_state === "awaiting_payment"
    ? `<article class="card"><button class="wide" id="cancel-order" data-id="${order.id}">Отменить неоплаченный заказ</button><div id="cancel-confirmation" hidden><p>Освободить весь резерв заказа №${order.id}?</p><button class="wide" id="confirm-cancel" data-id="${order.id}">Подтвердить отмену заказа</button></div><p id="cancel-status" role="status"></p></article>` : "";
}
function summary(data) {
  return `<p class="period-caption">${escape(data.start)} — ${escape(data.end)} · Москва, включительно</p>
    <div class="metric featured"><small>Денежный поток</small><strong>${money(data.cash_flow)}</strong></div>
    <div class="metric"><small>Учебный результат</small><strong>${money(data.result)}</strong></div>
    <div class="card"><h3>Из чего складывается итог</h3>
    ${row("Поступления",data.receipts)}${row("Подтверждённые возвраты",data.refunds)}${row("Операционные расходы",data.expenses)}${row("Себестоимость продаж · учебная",data.cost_of_sales)}${row("Восстановленная себестоимость",data.restored_cost)}</div>
    <details class="card"><summary>Формулы расчёта</summary><p class="formula">Денежный поток = поступления − подтверждённые возвраты − операционные расходы.</p><p class="formula">Учебный результат = поступления − подтверждённые возвраты − себестоимость продаж + восстановленная себестоимость − операционные расходы.</p><p class="muted">Возврат заказа прошлого периода может дать отрицательный результат в текущем. Себестоимость берётся из сохранённых позиций заказа. Закупочную стоимость не нужно повторно включать в расходы.</p></details>`;
}
function orderCard(order) {
  return `<article class="card"><div class="section-heading"><h3>Заказ №${order.id}</h3><strong>${money(order.total_kopecks)}</strong></div><p class="muted">${dateTime(order.created_at)}</p><span class="badge">${escape(order.status)}</span><span class="badge ${order.payment_status === "paid" ? "paid" : ""}">${escape(labels[order.payment_status])}</span>${saleNotice(order)}<button class="wide" data-order="${order.id}">Открыть карточку</button></article>`;
}
function operationCard(operation) {
  const category = {packaging:"Упаковка",advertising:"Реклама",transport:"Транспорт",other:"Прочее"}[operation.category];
  return `<article class="card"><div class="section-heading"><h3>${escape(kinds[operation.type])}${category ? " · " + category : ""}</h3><strong>${money(operation.amount_kopecks)}</strong></div><p>${escape(operation.description)}</p><p class="muted">${operation.accounting_date ? escape(operation.accounting_date) : dateTime(operation.occurred_at)} · Москва</p>${operation.order_id ? `<button class="wide" data-order="${operation.order_id}">Заказ №${operation.order_id}</button>` : ""}${operation.type === "expense" && operation.expense_id ? `<button class="wide" data-expense="${operation.expense_id}">Расход №${operation.expense_id} · детали и история</button>` : ""}</article>`;
}
function refundSchedule(refund) {
  return `<p>Попыток сверки: ${refund.attempts ?? 0}</p><p class="muted">Следующая попытка: ${refund.next_attempt_at ? dateTime(refund.next_attempt_at) + " · Москва" : "не назначена"}</p>`;
}
function refundProblemCard(refund) {
  return `<article class="card"><h3>Заказ №${refund.order_id} · ${refund.kind === "late_payment" ? "Поздняя оплата" : "Возврат продажи"}</h3><p>${escape(refund.label)}</p><p>${escape(refund.message || "Ошибок не сохранено.")}</p>${refund.sale_state === "payment_conflict" ? '<p class="muted">Конфликт оплаты сохранён в истории. Продажа не принята.</p>' : ""}${refundSchedule(refund)}<button class="wide" data-order="${refund.order_id}">Открыть карточку и сверить</button></article>`;
}
let refundBusy = false, refundIntent = null;
function refundEffect(refund) {
  if (refund?.kind === "late_payment") return "Возврат поздней оплаты. Товар и себестоимость не меняются.";
  if (refund?.state !== "succeeded") return "Возврат принятой продажи. До подтверждения деньги, товар и себестоимость не меняются.";
  if (refund.stock_restored) return "Возврат принятой продажи. Товар и сохранённая себестоимость восстановлены.";
  return "Исторический возврат принятой продажи: без нового складского движения. Сохранённая себестоимость восстановлена.";
}
function refundControls(order) {
  const refund = order.refund;
  const effect = refundEffect(refund);
  const canStart = order.payment_status === "paid" && !refund;
  const canRetry = refund?.state === "canceled";
  const action = canStart || canRetry ? `<button class="wide" id="request-refund" data-id="${order.id}" data-retry="${canRetry ? refund.id : ""}" data-kind="${refund?.kind || "sale"}" data-amount="${order.total_kopecks}">${canRetry ? "Новая попытка полного возврата" : "Полный тестовый возврат"}</button>` : "";
  return `<div id="refund-status">${refund ? `<p>${escape(refund.label)}</p><p class="muted">${effect}</p><p class="muted">${escape(refund.message)}</p>${refundSchedule(refund)}${refund.provider_refund_id ? `<p>ID возврата: <code>${escape(refund.provider_refund_id)}</code></p>` : ""}${refund.succeeded_at ? `<p>Подтверждён: ${dateTime(refund.succeeded_at)} · Москва</p>` : ""}` : "<p>Возврат не запрошен.</p>"}</div>${action}<div id="refund-confirmation" hidden></div><p class="muted">До подтверждения ЮKassa возврат не уменьшает показатели. Начатый возврат блокирует выдачу заказа. При неизвестном исходе нажмите «Обновить» для сверки. На вкладке «Склад» остатки и журнал перечитываются с сервера.</p>`;
}
function orderDetail(order) {
  const payment = order.payment;
  return `<button class="back" id="back">← К списку</button><article class="card"><h3>Заказ №${order.id}</h3><p>${escape(order.recipient_name)}</p><p class="muted">${dateTime(order.created_at)} · Москва</p><span class="badge">${escape(order.status)}</span><span class="badge">${escape(labels[order.payment_status])}</span>${saleNotice(order)}${order.items.map((item) => `<div class="item"><h3>${escape(item.product_name)}</h3><p>${item.volume_ml} мл · ${item.quantity} шт.</p><p>Цена заказа: ${money(item.price_kopecks)} × ${item.quantity} = ${money(item.price_kopecks * item.quantity)}</p><p class="muted">Учебная себестоимость: ${money(item.unit_cost_kopecks)} за шт.; ${money(item.unit_cost_kopecks * item.quantity)} за позицию</p></div>`).join("")}${row("Итого",order.total_kopecks)}${row("Снимок себестоимости",order.items.reduce((s,i) => s + i.unit_cost_kopecks * i.quantity,0))}${order.accepted_sale !== undefined ? row("Признанная себестоимость продажи",order.accepted_sale ? order.items.reduce((s,i) => s + i.unit_cost_kopecks * i.quantity,0) : 0) : ""}<p class="muted">Стоимость сохранена при оформлении. Получение — самовывоз.</p></article><article class="card"><h3>Платёж и возврат</h3>${payment ? `<p>Оплата: ${payment.state === "succeeded" ? "Подтверждена" : "Ожидает подтверждения"}</p>${payment.succeeded_at ? `<p>${dateTime(payment.succeeded_at)} · Москва</p>` : ""}<p>ID ЮKassa: <code>${escape(payment.provider_charge_id || "ещё нет")}</code></p><p>ID Telegram: <code>${escape(payment.telegram_charge_id || "ещё нет")}</code></p>` : "<p>Подтверждённого платежа нет.</p>"}${refundControls(order)}</article>${cancelControls(order)}`;
}
function activeReservations(reservations) {
  return `<h2 class="journal-title">Активные резервы</h2>${reservations.length ? reservations.map(r => `<article class="card"><h3>Резерв №${r.id} · Заказ №${r.order_id}</h3><p>${escape(r.recipient_name)}</p><p>Срок: ${dateTime(r.expires_at)} · Москва</p>${r.items.map(i => `<p>${escape(i.name)} · ${i.quantity} шт.</p>`).join("")}<button class="wide" data-order="${r.order_id}">Открыть заказ №${r.order_id}</button></article>`).join("") : '<div class="empty">Активных резервов нет.</div>'}`;
}
function inventoryView(data) {
  return `<p class="muted">Доступно = на складе − в резерве. Начальный запас вводится поступлением.</p>${data.items.length ? data.items.map(item => `<article class="card"><h3>${escape(item.name)}</h3><p class="muted">${escape(item.seed_key)} · ${item.volume_ml} мл</p><div class="stock-counts"><div>На складе<strong>${item.on_hand}</strong></div><div>В резерве<strong>${item.reserved}</strong></div><div>Доступно<strong>${item.available}</strong></div></div>${item.on_hand === 0 ? '<p class="muted">Товара на складе пока нет.</p>' : ""}</article>`).join("") : '<div class="empty">Товаров в каталоге пока нет.</div>'}${activeReservations(data.reservations || [])}<h2 class="journal-title">Журнал движений</h2>${data.movements.length ? data.movements.map(m => `<article class="card"><h3>${({reserve:"Резерв",receipt:"Поступление",consume:"Продажа",release:"Освобождение",refund:"Возврат продажи"})[m.type]} №${m.id} · ${escape(m.product_name)}</h3><p>На складе: ${m.delta_on_hand > 0 ? "+" : ""}${m.delta_on_hand} · В резерве: ${m.delta_reserved}</p><p class="muted">${dateTime(m.occurred_at)} · Москва · Автор: ${m.author_id ?? "система"}</p>${m.order_id ? `<p>Заказ №${m.order_id}${m.reservation_id ? ` · Резерв №${m.reservation_id}` : ""}</p>` : ""}${m.refund_request_id ? `<p>Возврат №${m.refund_request_id}</p>` : ""}${m.reason ? `<p>Причина: ${escape(releaseReasons[m.reason] || m.reason)}</p>` : ""}${m.payment_id ? `<p>Платёж: <code>${escape(m.payment_id)}</code></p>` : ""}<p>Ключ: <code>${escape(m.operation_key)}</code></p></article>`).join("") : '<div class="empty">Журнал движений пуст. Оформите первое поступление.</div>'}`;
}
async function load(append = false) {
  const run = ++generation;
  if (expenseDetailId) { expenseView = null; lockExpenseEdit(true); }
  $("status").innerHTML = '<div class="loading">Загружаем данные…</div>';
  $("content").setAttribute("aria-busy","true");
  $("more").hidden = true;
  if (tab === "inventory") { inventoryLoaded = false; lockInventory(true); }
  if (!append) { cursor = null; $("content").replaceChildren(); }
  try {
    const query = new URLSearchParams({...appliedPeriod,limit:"20"});
    if (append && cursor) query.set("cursor", cursor);
    if ($("filter").value && !detailId) query.set(tab === "orders" ? "payment_status" : "type", $("filter").value);
    const path = expenseDetailId ? `/api/expenses/id/${expenseDetailId}` : detailId ? `/api/orders/${detailId}` : tab === "inventory" ? "/api/inventory" : `/api/${tab}?${query}`;
    const data = await api(path);
    if (run !== generation) return;
    if (expenseDetailId) {
      $("content").innerHTML = expenseDetail(data);
      showExpenseEditor(data);
    } else if (detailId) $("content").innerHTML = orderDetail(data);
    else if (tab === "summary") $("content").innerHTML = summary(data);
    else if (tab === "inventory") {
      $("content").innerHTML = inventoryView(data);
      const selected = pendingInventory?.product_id || $("inventory-product").value;
      $("inventory-product").innerHTML = data.items.map(item => `<option value="${item.product_id}">${escape(item.name)}</option>`).join("");
      if (selected) $("inventory-product").value = String(selected);
      if (pendingInventory) $("inventory-quantity").value = String(pendingInventory.quantity);
      inventoryLoaded = true; lockInventory(!!pendingInventory || inventoryBusy);
    }
    else {
      if (!append && tab === "operations") $("content").innerHTML = `<p class="period-caption">${escape(data.start)} — ${escape(data.end)} · Москва, включительно</p>`;
      if (!append && !data.items.length) $("content").insertAdjacentHTML("beforeend", `<div class="empty">${tab === "orders" ? "Заказов с таким состоянием пока нет." : tab === "refund-problems" ? "Проблемных платежей и незавершённых возвратов нет." : "В выбранном периоде операций нет."}</div>`);
      else $("content").insertAdjacentHTML("beforeend",data.items.map(tab === "orders" ? orderCard : tab === "refund-problems" ? refundProblemCard : operationCard).join(""));
      cursor = data.next_cursor;
      $("more").hidden = !cursor;
    }
    $("status").replaceChildren();
    return data;
  } catch (error) {
    if (run !== generation) return;
    if (error.status === 401 || error.status === 403) {
      $("content").replaceChildren();
      $("inventory-product").innerHTML = "";
    }
    $("status").innerHTML = `<div class="error">${escape(errorMessage(error))}</div>`;
  } finally {
    if (run === generation) $("content").setAttribute("aria-busy","false");
  }
}
function controls() {
  const detail = detailId !== null || expenseDetailId !== null;
  $("inventory-panel").hidden = tab !== "inventory" || detail;
  $("expense-panel").hidden = tab === "orders" || tab === "inventory" || tab === "refund-problems" || detail;
  $("expense-lookup").hidden = tab === "orders" || tab === "inventory" || tab === "refund-problems" || detail;
  $("expense-editor").hidden = expenseDetailId === null;
  $("period").hidden = tab === "orders" || tab === "inventory" || tab === "refund-problems" || detail;
  $("filter-label").hidden = tab === "summary" || tab === "inventory" || tab === "refund-problems" || detail;
  $("filter-title").textContent = tab === "orders" ? "Состояние оплаты" : "Тип операции";
  $("section-title").textContent = expenseDetailId ? "История расхода" : detailId ? "Карточка заказа" : {summary:"Сводка",orders:"Заказы",operations:"Операции",inventory:"Склад","refund-problems":"Платежи и возвраты для сверки"}[tab];
}
document.querySelectorAll("[data-tab]").forEach((button) => button.addEventListener("click",() => {
  tab = button.dataset.tab; detailId = null; expenseDetailId = null;
  document.querySelectorAll("[data-tab]").forEach((b) => b.removeAttribute("aria-current"));
  button.setAttribute("aria-current","page");
  const options = tab === "orders" ? labels : kinds;
  $("filter").innerHTML = '<option value="">Все</option>' + Object.entries(options).map(([value,label]) => `<option value="${value}">${label}</option>`).join("");
  controls(); load();
}));
$("period").addEventListener("submit",(event) => {
  event.preventDefault();
  appliedPeriod = {start:$("start").value,end:$("end").value};
  load();
});
$("filter").addEventListener("change",() => load());
$("refresh").addEventListener("click",() => load());
$("more").addEventListener("click",() => load(true));
$("content").addEventListener("click",(event) => {
  if (event.target.closest("#cancel-order,#confirm-cancel")) return handleCancelClick(event);
  if (event.target.closest("#request-refund,#confirm-refund,#dismiss-refund")) return handleRefundClick(event);
  const button = event.target.closest("[data-order],[data-expense],#back");
  if (!button) return;
  detailId = button.dataset.order ? Number(button.dataset.order) : null;
  expenseDetailId = button.dataset.expense ? Number(button.dataset.expense) : null;
  controls();load();window.scrollTo({top:0,behavior:"smooth"});
});
let cancelBusy = false;
async function handleCancelClick(event) {
  const button = event.target.closest("#cancel-order,#confirm-cancel");
  if (!button || cancelBusy) return;
  if (button.id === "cancel-order") { $("cancel-confirmation").hidden = false; return; }
  const id = Number(button.dataset.id);
  if (detailId !== id) return;
  cancelBusy = true; button.disabled = true;
  $("cancel-status").textContent = "Отменяем заказ…";
  try {
    await api(`/api/orders/${id}/cancel`, {method:"POST",body:"{}"});
    if (detailId === id) await load();
  } catch (error) {
    if (detailId !== id) return;
    if (error.status === 401 || error.status === 403) {
      ++generation;
      $("content").replaceChildren(); $("status").innerHTML = `<div class="error">${escape(errorMessage(error))}</div>`;
    } else {
      // Supersede a GET started before this outcome, then reconcile the same order.
      const current = await load();
      if (detailId !== id) return;
      if (!current || current.sale_state !== "awaiting_payment" || current.payment_status !== "pending") return;
      const message = error.status === 409 ? error.message || "Заказ уже изменён. Обновите карточку."
        : "Ответ не подтверждён. Нажмите «Обновить» для сверки или повторите отмену: резерв освобождается один раз.";
      $("status").innerHTML = `<div class="error">${escape(message)}</div>`;
    }
  } finally { cancelBusy = false; }
}
async function handleRefundClick(event) {
  const button = event.target.closest("#request-refund,#confirm-refund,#dismiss-refund");
  if (!button || refundBusy) return;
  if (button.id === "request-refund") {
    refundIntent = {id:Number(button.dataset.id),kind:button.dataset.kind || "sale",retry_of:button.dataset.retry ? Number(button.dataset.retry) : null};
    $("refund-confirmation").hidden = false;
    $("refund-confirmation").innerHTML = refundIntent.kind === "late_payment" ? `<p>Вернуть позднюю оплату заказа №${refundIntent.id} полностью: ${money(Number(button.dataset.amount))}? Продажа не принята; склад и себестоимость не меняются.</p><button class="wide" id="confirm-refund">Подтверждаю полный тестовый возврат</button><button class="wide" id="dismiss-refund">Не запускать</button>` : `<p>Вернуть все товары заказа №${refundIntent.id} пригодными к продаже и всю сумму ${money(Number(button.dataset.amount))}? Учебная себестоимость будет восстановлена после подтверждения ЮKassa.</p><button class="wide" id="confirm-refund">Подтверждаю полный тестовый возврат</button><button class="wide" id="dismiss-refund">Не запускать</button>`;
    return;
  }
  if (button.id === "dismiss-refund") {
    refundIntent = null;
    $("refund-confirmation").hidden = true;
    return;
  }
  if (!refundIntent || detailId !== refundIntent.id) return;
  const intent = refundIntent;
  refundBusy = true;
  button.disabled = true;
  $("refund-status").textContent = "Запрос отправляется. Дождитесь ответа ЮKassa…";
  try {
    const data = {confirmed:true};
    if (intent.retry_of !== null) data.retry_of = intent.retry_of;
    await api(`/api/orders/${intent.id}/refund`,{method:"POST",body:JSON.stringify(data)});
    refundIntent = null;
    if (detailId === intent.id) await load();
  } catch (error) {
    if (detailId !== intent.id) return;
    $("refund-confirmation").hidden = true;
    if (error.status === 401 || error.status === 403) {
      $("content").replaceChildren();
      $("status").innerHTML = `<div class="error">${escape(errorMessage(error))}</div>`;
    } else if (error.status === 409) {
      $("refund-status").textContent = error.message || "Возврат недоступен. Обновите карточку.";
    } else {
      // Server owns the durable request/key. A GET reconciles an uncertain POST;
      // never invent a fresh attempt from a lost browser response.
      $("refund-status").textContent = "Ответ потерян: исход возврата неизвестен. Нажмите «Обновить» для сверки. Деньги пока не считаются возвращёнными.";
      const start = $("request-refund");
      if (start) start.disabled = true;
    }
  } finally {
    refundBusy = false;
  }
}
const expenseFields = ["expense-category","expense-amount","expense-date","expense-description"];
$("expense-date").value = today;
$("expense-date").max = today;
let pendingExpense = null, expenseBusy = false;
// Store only the draft and its key, never Telegram credentials. A reload can reconcile it.
try { pendingExpense = JSON.parse(window.sessionStorage?.getItem("scentory-pending-expense") || "null"); } catch {}
function lockExpense(locked) { expenseFields.forEach(id => { $(id).disabled = locked; }); }
function expenseStatus(text, isError = false) {
  $("expense-status").innerHTML = `<div class="${isError ? "error" : "notice"}">${escape(text)}</div>`;
}
function forgetExpense() {
  pendingExpense = null;
  try { window.sessionStorage?.removeItem("scentory-pending-expense"); } catch {}
  lockExpense(false);
}
function confirmedExpense(value) {
  const amount = pendingExpense.amount.replace(",", ".").split(".");
  const kopecks = BigInt(amount[0]) * 100n + BigInt((amount[1] || "").padEnd(2,"0"));
  if (value.category !== pendingExpense.category || value.accounting_date !== pendingExpense.date ||
      value.description !== pendingExpense.description.trim() || BigInt(value.amount_kopecks) !== kopecks) {
    throw {status:409};
  }
  forgetExpense();
  $("expense-amount").value = "";
  $("expense-description").value = "";
  $("expense-save").textContent = "Записать новый расход";
  expenseStatus(`Расход №${value.id} записан: ${money(value.amount_kopecks)}. Дата учёта: ${value.accounting_date}. Сводка и журнал обновляются за применённый период ${appliedPeriod.start} — ${appliedPeriod.end}.`);
  load();
}
async function reconcileExpense() {
  try {
    const value = await api("/api/expenses/" + encodeURIComponent(pendingExpense.idempotency_key));
    confirmedExpense(value);
    return true;
  } catch (error) {
    if (error.status === 404) return false;
    throw error;
  }
}
$("expense-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (expenseBusy) return;
  expenseBusy = true;
  $("expense-save").disabled = true;
  let attempted = false;
  try {
    if (pendingExpense) {
      expenseStatus("Сверяем результат предыдущей записи…");
      if (await reconcileExpense()) return;
    } else {
      pendingExpense = {idempotency_key:window.crypto.randomUUID(),category:$("expense-category").value,
        amount:$("expense-amount").value,date:$("expense-date").value,description:$("expense-description").value};
      try { window.sessionStorage?.setItem("scentory-pending-expense",JSON.stringify(pendingExpense)); } catch {}
    }
    lockExpense(true);
    expenseStatus("Записываем расход. Дождитесь подтверждения сервера…");
    attempted = true;
    confirmedExpense(await api("/api/expenses",{method:"POST",body:JSON.stringify(pendingExpense)}));
  } catch (error) {
    if (error.status === 400) {
      forgetExpense();
      expenseStatus(error.message || "Проверьте категорию, сумму, дату и описание.",true);
    } else if (error.status === 409) {
      forgetExpense();
      expenseStatus("Конфликт: этот ключ связан с другими данными. Запись этой формы не подтверждена. Проверьте журнал. Для отдельного расхода нажмите «Записать как новый расход».",true);
      $("expense-save").textContent = "Записать как новый расход";
    } else if (error.status === 401 || error.status === 403) {
      expenseStatus(errorMessage(error),true);
    } else {
      expenseStatus("Связь прервалась: результат записи пока неизвестен. Сверяем состояние…",true);
      if (attempted) {
        try { if (await reconcileExpense()) return; } catch {}
      }
      expenseStatus("Результат записи не подтверждён. Проверьте соединение и нажмите «Сверить и повторить». Повтор использует прежний ключ и не создаст дубль. Поля сохранены до сверки.",true);
      $("expense-save").textContent = "Сверить и повторить";
    }
  } finally {
    expenseBusy = false;
    $("expense-save").disabled = false;
  }
});
if (pendingExpense) {
  $("expense-category").value = pendingExpense.category;
  $("expense-amount").value = pendingExpense.amount;
  $("expense-date").value = pendingExpense.date;
  $("expense-description").value = pendingExpense.description;
  lockExpense(true);
  $("expense-panel").open = true;
  $("expense-save").textContent = "Сверить и повторить";
  expenseStatus("Есть неподтверждённый расход. Сверьте результат перед новой записью.",true);
}
const editFields = ["edit-category","edit-amount","edit-date","edit-description"];
let expenseView = null, editBusy = false, pendingChange = null;
try { pendingChange = JSON.parse(window.sessionStorage?.getItem("scentory-pending-change") || "null"); } catch {}
$("edit-date").max = today;
function editStatus(text, error = false) {
  $("edit-status").innerHTML = `<div class="${error ? "error" : "notice"}">${escape(text)}</div>`;
}
function lockExpenseEdit(locked) {
  editFields.forEach(id => { $(id).disabled = locked; });
  $("edit-save").disabled = locked;
  $("edit-cancel").disabled = locked;
  $("edit-cancel-confirm").disabled = locked;
}
function expenseDetail(data) {
  const statuses = {active:"Действующая",replaced:"Заменённая",cancelled:"Отменённая · не влияет на итоги"};
  const categories = {packaging:"Упаковка",advertising:"Реклама",transport:"Транспорт",other:"Прочее"};
  return `<button class="back" id="back">← К списку</button><h3>Расход №${data.id} · версия ${data.revision}</h3>
    <p>${data.state === "cancelled" ? "Расход отменён. История сохранена." : "Действующая версия учитывается в сводке и журнале."}</p>
    <h3>Все версии</h3>${data.history.map(r => `<article class="card"><span class="badge">${escape(statuses[r.status])}</span>
    <h3>Версия ${r.revision} · ${escape(categories[r.category])}</h3><strong>${money(r.amount_kopecks)}</strong>
    <p>Дата учёта: ${escape(r.accounting_date)}</p><p>${escape(r.description)}</p>
    <p class="muted">Автор: Telegram ID ${escape(r.author_id)} · Записано ${dateTime(r.recorded_at)} · Москва</p></article>`).join("")}`;
}
function showExpenseEditor(data) {
  expenseView = data;
  const draft = pendingChange?.id === data.id ? pendingChange.data : null;
  $("edit-category").value = draft?.category ?? data.category;
  $("edit-amount").value = draft?.amount ?? (BigInt(data.amount_kopecks) / 100n + "." + String(BigInt(data.amount_kopecks) % 100n).padStart(2,"0"));
  $("edit-date").value = draft?.date ?? data.accounting_date;
  $("edit-description").value = draft?.description ?? data.description;
  lockExpenseEdit(editBusy || !!pendingChange || data.state === "cancelled");
  $("edit-cancel-confirm").hidden = true;
  $("edit-reconcile").hidden = !pendingChange;
  $("edit-reload").hidden = true;
  if (pendingChange) editStatus(`Есть неподтверждённое изменение расхода №${pendingChange.id}. Сначала сверьте его результат.`,true);
}
function clearChange() {
  pendingChange = null;
  try { window.sessionStorage?.removeItem("scentory-pending-change"); } catch {}
  $("edit-reconcile").hidden = true;
}
function confirmChange(value) {
  const draft = pendingChange.data;
  if (value.id !== pendingChange.id || value.request_key !== draft.idempotency_key ||
      value.revision !== draft.expected_revision + 1 ||
      value.state !== (pendingChange.cancel ? "cancelled" : "active")) throw {status:409};
  if (!pendingChange.cancel) {
    const amount = draft.amount.replace(",", ".").split(".");
    const kopecks = BigInt(amount[0]) * 100n + BigInt((amount[1] || "").padEnd(2,"0"));
    if (value.category !== draft.category || value.accounting_date !== draft.date ||
        value.description !== draft.description.trim() || BigInt(value.amount_kopecks) !== kopecks) throw {status:409};
  }
  const id = pendingChange.id;
  clearChange();
  expenseDetailId = id; detailId = null;
  editStatus(`Расход №${id}: ${value.state === "cancelled" ? "отмена" : "исправление"} подтверждено. Прошлые периоды пересчитаны; сводка и журнал при открытии покажут действующие данные.`);
  controls(); load();
}
async function reconcileChange() {
  try {
    const value = await api(`/api/expenses/id/${pendingChange.id}/changes/${encodeURIComponent(pendingChange.data.idempotency_key)}`);
    confirmChange(value);return true;
  } catch (error) {
    if (error.status === 404) return false;
    throw error;
  }
}
async function saveChange(cancel = false) {
  if (editBusy || (!pendingChange && (!expenseView || expenseView.state === "cancelled"))) return;
  editBusy = true;lockExpenseEdit(true);$("edit-reconcile").disabled = true;
  let attempted = false;
  try {
    if (pendingChange) {
      editStatus("Сверяем результат предыдущего изменения…");
      if (await reconcileChange()) return;
    } else {
      const data = {idempotency_key:window.crypto.randomUUID(),expected_revision:expenseView.revision};
      if (!cancel) Object.assign(data,{category:$("edit-category").value,amount:$("edit-amount").value,
        date:$("edit-date").value,description:$("edit-description").value});
      pendingChange = {id:expenseView.id,cancel,data};
      try { window.sessionStorage?.setItem("scentory-pending-change",JSON.stringify(pendingChange)); } catch {}
    }
    editStatus("Сохраняем изменение. Дождитесь подтверждения сервера…");
    attempted = true;
    confirmChange(await api(`/api/expenses/id/${pendingChange.id}${pendingChange.cancel ? "/cancel" : ""}`,
      {method:pendingChange.cancel ? "POST" : "PUT",body:JSON.stringify(pendingChange.data)}));
  } catch (error) {
    if (error.status === 409) {
      clearChange();expenseView = null;
      editStatus("Конфликт: версия формы устарела или ключ связан с другим изменением. Ваши данные не перезаписаны. Загрузите актуальную версию и проверьте историю перед новой правкой.",true);
      $("edit-reload").hidden = false;
    } else if (error.status === 400 || error.status === 404) {
      clearChange();
      editStatus(error.message || "Расход не найден. Обновите данные.",true);
    } else if (error.status === 401 || error.status === 403) {
      editStatus(errorMessage(error),true);
    } else {
      if (attempted) { try { if (await reconcileChange()) return; } catch {} }
      editStatus("Результат изменения не подтверждён. Поля сохранены. Нажмите «Сверить и повторить изменение»: сначала проверим результат, повтор сохранит прежний ключ.",true);
    }
  } finally {
    editBusy = false;$("edit-reconcile").disabled = false;
    $("edit-reconcile").hidden = !pendingChange;
    lockExpenseEdit(!!pendingChange || !expenseView || expenseView.state === "cancelled");
  }
}
$("expense-edit-form").addEventListener("submit",event => { event.preventDefault();return saveChange(); });
$("edit-cancel").addEventListener("click",() => { $("edit-cancel-confirm").hidden = false; });
$("edit-cancel-confirm").addEventListener("click",() => saveChange(true));
$("edit-reconcile").addEventListener("click",() => saveChange());
$("edit-reload").addEventListener("click",() => { editStatus("Загружаем актуальную версию…");load(); });
$("expense-lookup").addEventListener("submit",event => {
  event.preventDefault();expenseDetailId = Number($("expense-number").value);detailId = null;controls();load();
});
if (pendingChange) { expenseDetailId = pendingChange.id; controls(); }
let pendingInventory = null, inventoryBusy = false, inventoryLoaded = false;
try { pendingInventory = JSON.parse(window.sessionStorage?.getItem("scentory-pending-inventory") || "null"); } catch {}
function lockInventory(locked) {
  ["inventory-product","inventory-quantity"].forEach(id => { $(id).disabled = locked; });
  $("inventory-save").disabled = inventoryBusy || (!inventoryLoaded && !pendingInventory);
}
function inventoryStatus(message, error = false) {
  $("inventory-status").innerHTML = `<div class="${error ? "error" : "notice"}">${escape(message)}</div>`;
}
function confirmedInventory(result) {
  if (result.operation_key !== pendingInventory.idempotency_key || result.product_id !== pendingInventory.product_id ||
      result.delta_on_hand !== pendingInventory.quantity) throw {status:409};
  pendingInventory = null;
  try { window.sessionStorage?.removeItem("scentory-pending-inventory"); } catch {}
  $("inventory-quantity").value = "";
  $("inventory-save").textContent = "Записать новое поступление";
  inventoryStatus(`Поступление №${result.id} записано. Остатки и журнал перечитываются с сервера.`);
  if (tab === "inventory") load();
}
async function saveInventory() {
  if (inventoryBusy || (!inventoryLoaded && !pendingInventory)) return;
  if (!pendingInventory) {
    const quantity = $("inventory-quantity").value;
    if (!/^[0-9]+$/.test(quantity) || !Number.isSafeInteger(Number(quantity)) || Number(quantity) <= 0 || !$("inventory-product").value) {
      inventoryStatus("Выберите товар и положительное целое количество.",true);return;
    }
    pendingInventory = {product_id:Number($("inventory-product").value),quantity:Number(quantity),idempotency_key:crypto.randomUUID()};
    try { window.sessionStorage?.setItem("scentory-pending-inventory",JSON.stringify(pendingInventory)); } catch {}
  }
  inventoryBusy = true;lockInventory(true);
  inventoryStatus("Проверяем и записываем поступление…");
  try {
    let result;
    try { result = await api("/api/inventory/receipts/" + encodeURIComponent(pendingInventory.idempotency_key)); }
    catch (error) { if (error.status !== 404) throw error; }
    if (!result) result = await api("/api/inventory/receipts",{method:"POST",body:JSON.stringify(pendingInventory)});
    confirmedInventory(result);
  } catch (error) {
    if (error.status === 400) {
      pendingInventory = null;
      try { window.sessionStorage?.removeItem("scentory-pending-inventory"); } catch {}
      inventoryStatus(error.message || "Проверьте товар и целое количество.",true);
    } else if (error.status === 401 || error.status === 403) {
      inventoryLoaded = false;$("content").replaceChildren();$("inventory-product").innerHTML = "";
      inventoryStatus(errorMessage(error),true);
    } else if (error.status === 409) {
      inventoryStatus("Ключ уже связан с другим поступлением. Проверьте журнал; новая операция не отправлена.",true);
    } else inventoryStatus("Результат не подтверждён. Нажмите «Сверить и повторить»: проверим запись и сохраним прежний ключ.",true);
  } finally {
    inventoryBusy = false;lockInventory(!!pendingInventory || !inventoryLoaded);
    if (pendingInventory) $("inventory-save").textContent = "Сверить и повторить";
  }
}
$("inventory-form").addEventListener("submit",event => { event.preventDefault();return saveInventory(); });
if (pendingInventory) {
  $("inventory-save").textContent = "Сверить и повторить";
  inventoryStatus("Есть неподтверждённое поступление. Откройте склад и сверяйте прежнюю операцию.");
}
load();
