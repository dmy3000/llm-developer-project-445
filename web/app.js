/* Чат-фронтенд (готовое): SSE-поток хода оркестратора + карточка действия.
 *
 * Оркестратор присылает события:
 *   {type:"plan", agents:[...]}            — план: какие доменные агенты пошли
 *   {type:"card", pending_id, card}        — карточка действия, ждём подтверждение
 *   {type:"reply", text, sources?}         — финальный ответ
 *   {type:"error", detail}                 — сбой хода
 *   {type:"done"}                          — ход завершён
 *
 * Подтверждение: POST /api/cards/{pending_id}/decision {"answer":"yes"|"no"}.
 */
const BACKEND = 'http://127.0.0.1:8000';
const CARD_RECOVERY_TIMEOUT_MS = 10000;

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
// Ответ модели приходит в markdown: жирный и маркеры списка, остальное выводится как текст.
const md = s => esc(s).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/^[-*] /gm, '• ');
const log = $('log');
let sessionId = null;
let busy = false;
const cardDecisions = new WeakMap();
const cardRecoveries = new Map();
const recoveryMessages = new Map();
const confirmationTurns = new Map();
const restoringCards = new Set();
let confirmationPhrases = new Set();
let confirmationVersion = 0;
const resultStatuses = ['checking_result', 'confirmed', 'unavailable'];
const recoveryStatuses = ['processing', 'waiting', 'pending', ...resultStatuses];
const recoveryText = {
  processing: 'Статус карточки пока неизвестен.',
  waiting: 'Карточка ещё не подготовлена.',
  pending: 'Ответ чата прервался до получения карточки.',
  checking_result: 'Ожидаем итог операции',
  confirmed: 'Можно проверить запись аудита',
  unavailable: 'Запись аудита пока недоступна',
};


function addMsg(cls, text, extra) {
  const div = document.createElement('div');
  div.className = `msg ${cls}`;
  if (cls === 'bot') div.innerHTML = md(text);
  else div.textContent = text;
  if (extra) {
    const src = document.createElement('span');
    src.className = 'src';
    src.textContent = extra;
    div.appendChild(src);
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}

function addCard(pendingId, card, message, retryRef = null) {
  if (!(card.ttl_sec > 0)) return;
  const existing = $(`card-${pendingId}`);
  if (existing && (!retryRef || existing.classList.contains('done'))) return;
  const div = document.createElement('div');
  div.className = 'card';
  div.id = `card-${pendingId}`;
  const rows = Object.entries(card.rows || card)
    .filter(([k, v]) => typeof v !== 'object' && k !== 'action' && k !== 'ttl_sec')
    .map(([k, v]) => `<tr><td>${esc(k)}</td><td><b>${esc(v)}</b></td></tr>`).join('');
  div.innerHTML = `
    <h4>Требуется подтверждение</h4>
    <table>${rows}</table>
    <div class="ttl">истекает через ${esc(card.ttl_sec)} с · действие: ${esc(card.action || '')}</div>
    <div class="btns">
      <button class="yes">Подтверждаю</button>
      <button>Отменить</button>
    </div>`;
  const [yes, no] = div.querySelectorAll('button');
  no.disabled = Boolean(retryRef);
  const showVerification = recovery => {
    div.querySelector('.ttl').textContent = recoveryText.processing;
    yes.textContent = 'Проверить статус карточки';
    yes.disabled = verificationInProgress(recovery);
    no.disabled = true;
  };
  const showPending = (current, recovery) => {
    div.querySelector('.ttl').textContent = `истекает через ${current.ttl_sec} с · действие: ${current.action || ''}`;
    yes.textContent = 'Подтверждаю';
    yes.disabled = recovery.requests.size > 0;
    no.disabled = Boolean(retryRef) || recovery.requests.size > 0;
  };
  const showResult = recovery => {
    retryRef = null;
    const confirmed = recovery.status !== 'checking_result';
    div.querySelector('h4').textContent = confirmed ? 'Действие выполнено' : 'Проверка результата';
    div.querySelector('.ttl').textContent = recoveryText[recovery.status];
    yes.textContent = 'Проверить результат';
    no.disabled = true;
    yes.disabled = recovery.requests.size > 0;
  };
  const applyDecision = (data, source = message) => {
    // Запоминаем аудит и для карточки, уже закрытой другим ответом.
    if (['added', 'exists'].includes(data.audit_state)) {
      showCardRecovery(source, { ...data, pending_id: pendingId });
      return;
    }
    if (div.classList.contains('done')) return;
    const recovery = cardRecoveries.get(pendingId);
    if (data.audit_state === 'unavailable' || data.state === 'confirmed'
        || data.reconcile_only || data.state === 'checking_result') {
      showCardRecovery(source, { ...data, pending_id: pendingId });
    } else if (data.retry_required && retryRef) {
      if (recovery?.verifyMessage) renderCardRecovery(recovery);
      else yes.disabled = false;
    } else if (data.pending) {
      if (recovery?.verifyMessage) renderCardRecovery(recovery);
      else {
        const checking = Boolean(recovery?.requests.size);
        yes.disabled = checking;
        if (data.state === 'not_submitted' && !retryRef) no.disabled = checking;
      }
    } else if (data.outcome || ['expired', 'rejected', 'denied', 'replaced'].includes(data.state)) {
      closeCard(pendingId, data.outcome || data.state);
    }
  };
  cardDecisions.set(div, { applyDecision, showResult, showVerification, showPending });
  const decide = async answer => {
    if (cardRecoveries.get(pendingId)?.verifyMessage || div.classList.contains('done')) return;
    [yes, no].forEach(b => b.disabled = true);
    try {
      const r = await fetch(`${BACKEND}/api/cards/${pendingId}/decision`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: sessionId, answer, retry_ref: retryRef }),
      });
      if (r.status >= 500) throw new Error('Сервер недоступен');
      const data = await r.json();
      addMsg('bot', data.text || `исход: ${data.outcome || data.detail || '?'}`);
      applyDecision(data);
    } catch (e) {
      addMsg('sys', 'Результат не получен. Попробуйте ещё раз.');
      if (div.classList.contains('done')) return;
      const recovery = cardRecoveries.get(pendingId);
      if (recovery?.verifyMessage || resultStatuses.includes(recovery?.status)) renderCardRecovery(recovery);
      else (answer === 'yes' ? yes : no).disabled = false;
    }
  };
  yes.onclick = () => {
    const recovery = cardRecoveries.get(pendingId);
    if (recovery?.verifyMessage || resultStatuses.includes(recovery?.status)) return checkCardRecovery(recovery);
    return decide('yes');
  };
  no.onclick = () => decide('no');
  if (existing) existing.replaceWith(div);
  else log.appendChild(div);
  const recovery = getCardRecovery(message, pendingId);
  recovery.sourceMessage ??= message;
  renderCardRecovery(recovery);
  log.scrollTop = log.scrollHeight;
}

async function openSession() {
  const user = $('user').value;
  const r = await fetch(`${BACKEND}/api/session`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ user }),
  });
  const data = await r.json();
  if (data.error) { addMsg('sys', `не удалось открыть сессию: ${data.error}`); return; }
  sessionId = data.session_id;
  confirmationPhrases = new Set(data.card_confirmation_phrases);
  $('session-state').textContent = `сессия ${sessionId}`;
  $('session-sub').textContent = `${data.name} · ${data.role}`;
  $('text').disabled = false;
  $('send').disabled = false;
  $('tools').innerHTML = `<b>Видимые инструменты (${(data.visible_tools || []).length})</b>` +
    (data.visible_tools || []).map(t => `<div class="t">${esc(t)}</div>`).join('');
  addMsg('sys', `сессия открыта для ${data.name} (${data.role})`);
}

function closeCard(pendingId, outcome) {
  if (!pendingId) return;
  const recovery = cardRecoveries.get(pendingId);
  const wasVerifying = Boolean(recovery?.verifyMessage);
  if (recovery) {
    if (recovery.status !== 'audited') recovery.status = 'closed';
    clearCardVerification(recovery, true);
    recovery.notice?.remove();
    recovery.notice = null;
  }
  const card = $(`card-${pendingId}`);
  if (!card) return;
  card.classList.add('done');
  if (outcome) {
    const succeeded = ['executed', 'duplicate', 'updated', 'toggled', 'confirmed'].includes(outcome);
    card.querySelector('h4').textContent = succeeded ? 'Действие выполнено' : 'Карточка закрыта';
    card.querySelector('.ttl')?.remove();
  }
  if (wasVerifying) card.querySelector('.btns')?.remove();
  else card.querySelectorAll('button').forEach(button => { button.disabled = true; });
}

async function recoveryStatus(message, part) {
  const query = new URLSearchParams({ session_id: message.session_id, message_id: message.message_id });
  try {
    const response = await fetch(`${BACKEND}/api/chat/${part}/status?${query}`, {
      signal: AbortSignal.timeout(5000),
    });
    if (response.status === 404) return { state: 'missing' };
    if (!response.ok) return null;
    return await response.json();
  } catch {
    return null;
  }
}

function showTicketRecovery(message, status) {
  if (status && !['pending', 'completed', 'processing'].includes(status.state)) return false;
  const canRetry = status?.state === 'pending' || status?.state === 'completed';
  const notice = addMsg('sys', canRetry ? 'Результат обращения не получен. ' : 'Статус обращения пока неизвестен. ');
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = canRetry ? 'Повторить отправку' : 'Проверить отправку';
  notice.appendChild(button);
  button.onclick = async () => {
    if (!canRetry) {
      button.disabled = true;
      const current = await recoveryStatus(message, 'ticket');
      button.disabled = false;
      if (current === null || current.state === 'processing') return;
      notice.remove();
      if (!showTicketRecovery(message, current)) {
        addMsg('sys', 'Повтор отправки обращения для этого сообщения недоступен.');
      }
      return;
    }
    if (busy) return;
    busy = true;
    button.disabled = $('send').disabled = true;
    try {
      const response = await fetch(`${BACKEND}/api/chat/ticket/retry`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(message),
      });
      if (response.status >= 500) throw new Error('Сервер недоступен');
      const result = await response.json();
      if (result.state === 'completed') {
        closeCard(result.closed_card_id);
        notice.remove();
        addMsg('bot', result.text);
      } else if (result.state === 'pending') {
        addMsg('sys', result.text);
      } else {
        notice.remove();
        addMsg('sys', result.text || 'Не удалось восстановить отправку обращения.');
      }
    } catch {
      addMsg('sys', 'Связь с сервером недоступна. Повторите отправку обращения.');
    } finally {
      busy = false;
      button.disabled = $('send').disabled = false;
    }
  };
  return true;
}

async function requestCardRecovery(message) {
  const response = await fetch(`${BACKEND}/api/chat/card/recover`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: message.session_id, message_id: message.message_id }),
    signal: AbortSignal.timeout(CARD_RECOVERY_TIMEOUT_MS),
  });
  if (response.status >= 500) throw new Error('Сервер недоступен');
  return response.json();
}

function getCardRecovery(message, pendingId) {
  const messageId = message.message_id;
  const bound = recoveryMessages.get(messageId);
  if (!pendingId && bound) return bound;

  const unresolved = bound && !bound.pendingId ? bound : null;
  const known = pendingId && cardRecoveries.get(pendingId);
  const recovery = known || unresolved || { message, status: null, requests: new Set() };
  if (pendingId) {
    recovery.pendingId = pendingId;
    cardRecoveries.set(pendingId, recovery);
    if (unresolved && unresolved !== recovery) {
      unresolved.notice?.remove();
      for (const request of unresolved.requests) recovery.requests.add(request);
      if (unresolved.verifyMessage && ![...resultStatuses, 'audited', 'closed'].includes(recovery.status)) {
        attachCardVerification(recovery, unresolved.verifyMessage, unresolved.confirmations);
      }
      for (const turn of unresolved.confirmations || []) turn.recoveries.delete(unresolved);
      unresolved.confirmations?.clear();
      unresolved.mergedInto = recovery;
    }
  }
  recoveryMessages.set(messageId, recovery);
  return recovery;
}

function bindCardRecovery(message, result) {
  // Оба сообщения должны разделять блокировку до обновления кнопки.
  if (result?.pending_id && result.source_message_id) {
    const source = { ...message, message_id: result.source_message_id };
    const recovery = getCardRecovery(source, result.pending_id);
    recovery.sourceMessage = source;
  }
  return getCardRecovery(message, result?.pending_id);
}

function attachCardVerification(recovery, source, turns) {
  recovery.verifyMessage ??= source;
  recovery.status ??= 'pending';
  recovery.confirmations ??= new Set();
  for (const turn of turns) {
    recovery.confirmations.add(turn);
    turn.recoveries.add(recovery);
  }
}

function lockCardVerification(recovery, source, turns) {
  attachCardVerification(recovery, source, turns);
  renderCardRecovery(recovery);
}

function clearCardVerification(recovery, closed = false) {
  recovery.verifyMessage = null;
  for (const turn of recovery.confirmations || []) {
    turn.recoveries.delete(recovery);
    if (closed && !turn.recoveries.size) {
      turn.retired = true;
      confirmationTurns.delete(turn.message.message_id);
      const notice = recoveryMessages.get(turn.message.message_id);
      if (notice && !notice.pendingId) {
        notice.status = 'closed';
        renderCardRecovery(notice);
      }
    }
  }
  recovery.confirmations?.clear();
}

function verificationInProgress(recovery) {
  return recovery.requests.size > 0 || [...(recovery.confirmations || [])]
    .some(turn => turn.streaming || turn.statusRequest);
}

function renderCardRecovery(recovery) {
  const card = recovery.pendingId && $(`card-${recovery.pendingId}`);
  const result = resultStatuses.includes(recovery.status);
  if (recovery.status === 'audited') closeCard(recovery.pendingId, 'confirmed');
  if (card || !recovery.status || recovery.status === 'audited' || recovery.status === 'closed') {
    recovery.notice?.remove();
    recovery.notice = null;
    if (card && !card.classList.contains('done')) {
      const controls = cardDecisions.get(card);
      if (result) controls.showResult(recovery);
      else if (recovery.verifyMessage) controls.showVerification(recovery);
      else if (recovery.verifiedCard) {
        controls.showPending(recovery.verifiedCard, recovery);
        if (!recovery.requests.size) recovery.verifiedCard = null;
      }
    }
    return;
  }
  if (!recovery.notice) {
    recovery.notice = addMsg('sys', recoveryText[recovery.status]);
    recovery.button = document.createElement('button');
    recovery.button.type = 'button';
    recovery.button.onclick = () => checkCardRecovery(recovery);
    recovery.notice.appendChild(recovery.button);
  }
  const prefix = ['confirmed', 'unavailable'].includes(recovery.status) ? 'Действие выполнено. ' : '';
  const verifyStatus = recovery.verifyMessage || recovery.status === 'processing';
  recovery.notice.firstChild.textContent = prefix + recoveryText[verifyStatus && !result ? 'processing' : recovery.status] + ' ';
  recovery.button.textContent = result ? 'Проверить результат' : (
    verifyStatus ? 'Проверить статус карточки' : 'Восстановить карточку'
  );
  recovery.button.disabled = verifyStatus && !result ? verificationInProgress(recovery) : recovery.requests.size > 0;
}

function showCardRecovery(message, result) {
  if (result?.state === 'missing') return false;
  const status = ['added', 'exists'].includes(result?.audit_state) ? 'audited' : (
    result?.audit_state === 'unavailable' ? 'unavailable' : (
      result?.reconcile_only ? 'checking_result' : result?.state || 'processing'
    )
  );
  const recovery = bindCardRecovery(message, result);
  if (recovery.status === 'audited') return true;
  if (status === 'audited') {
    recovery.status = status;
  } else if (recovery.status === 'closed') {
    return true;
  } else if (recoveryStatuses.includes(status)) {
    if (resultStatuses.includes(status) && !resultStatuses.includes(recovery.status)) {
      recovery.message = message;
      recovery.verifyMessage = null;
    }
    if (recoveryStatuses.indexOf(status) >= recoveryStatuses.indexOf(recovery.status)) recovery.status = status;
  } else {
    recovery.status = 'closed';
    closeCard(recovery.pendingId, result.outcome || result.state);
    if (result.text) addMsg('sys', result.text);
  }
  renderCardRecovery(recovery);
  return true;
}

function recordConfirmationTarget(turn, result) {
  if (!result?.pending_id) return;
  turn.pendingId = result.pending_id;
  const target = cardRecoveries.get(result.pending_id)?.sourceMessage;
  turn.targetSource = target?.session_id === turn.message.session_id &&
    (!result.source_message_id || result.source_message_id === target.message_id) ? target : null;
}

function isOtherCardConfirmation(recovery, turn) {
  const source = recovery.verifyMessage;
  return turn.targetSource?.session_id === source.session_id &&
    turn.targetSource.message_id !== source.message_id;
}

function canCheckWaitingCard(recovery) {
  return !recovery.pendingId && recovery.verifyMessage &&
    [...recovery.confirmations].every(turn => isOtherCardConfirmation(recovery, turn));
}

function recheckWaitingCard(recovery) {
  if (recovery.waitingCheck === 'waiting' && canCheckWaitingCard(recovery)) {
    void checkCardRecovery(recovery, false);
  }
}

function checkConfirmation(turn) {
  if (turn.retired) return { shown: true };
  if (turn.streaming) return;
  if (turn.statusRequest) return turn.statusRequest;
  const { message } = turn;
  turn.statusRequest = recoveryStatus(message, 'card').then(status => {
    if (turn.retired) {
      const target = status?.pending_id && cardRecoveries.get(status.pending_id);
      if (!target || ['audited', 'closed'].includes(target.status)) return { shown: true };
      turn.retired = false;
      if (status.state === 'processing') confirmationTurns.set(message.message_id, turn);
    }
    let recovery;
    if (status?.pending_id) {
      recordConfirmationTarget(turn, status);
      recovery = bindCardRecovery(message, status);
    }
    if (status && !['processing', 'missing'].includes(status.state)) {
      turn.status = status;
      confirmationTurns.delete(message.message_id);
    }
    if (recovery && ['processing', 'not_submitted'].includes(status.state) && status.source_message_id &&
        ![...resultStatuses, 'audited', 'closed'].includes(recovery.status)) {
      lockCardVerification(recovery, recovery.sourceMessage, [turn]);
    }
    if (!turn.status) {
      const missing = status?.state === 'missing';
      const shown = turn.recoveries.size > 0 || [...recoveryMessages.values()].some(recovery =>
        recovery.message.message_id !== message.message_id && recovery.requests.size &&
        ['waiting', 'pending', 'processing'].includes(recovery.status)) ||
        showCardRecovery(message, missing ? null : status);
      return { shown, missing };
    }
    return { shown: status.state === 'not_submitted' || showCardRecovery(message, status) };
  }).finally(() => {
    turn.statusRequest = null;
    for (const recovery of turn.recoveries) {
      renderCardRecovery(recovery);
      recheckWaitingCard(recovery);
    }
  });
  for (const recovery of turn.recoveries) renderCardRecovery(recovery);
  return turn.statusRequest;
}

async function verifyRecoveredCard(recovery, retryConfirmation = false) {
  const message = recovery.verifyMessage;
  const version = confirmationVersion;
  const waitingForCard = () => recovery.waitingCheck && !recovery.pendingId;
  const relevant = () => [...recovery.confirmations].filter(turn => !turn.retired &&
    (waitingForCard() ? !isOtherCardConfirmation(recovery, turn) :
      (!turn.pendingId || turn.pendingId === recovery.pendingId)));
  const unresolved = () => relevant().filter(turn => !turn.status);
  const latest = () => relevant().reduce((previous, turn) => (
    !previous || turn.version > previous.version ? turn : previous
  ), null);
  // Пока текстовое «да» обрабатывается, статус исходного сообщения ещё может быть pending.
  const results = await Promise.all(unresolved().map(turn => retryConfirmation ? checkConfirmation(turn) : turn.statusRequest));
  const closureOnly = retryConfirmation && results.some(result => result?.missing);
  if (recovery.verifyMessage !== message || version !== confirmationVersion ||
      (unresolved().length && !closureOnly) || ['audited', 'closed'].includes(recovery.status)) return;

  const checkingWaitingCard = Boolean(waitingForCard());
  if (checkingWaitingCard) {
    if (!canCheckWaitingCard(recovery) || closureOnly) return;
    recovery.waitingCheck = 'checked';
  }
  const confirmation = latest();
  if (!closureOnly && confirmation && (confirmation.status?.state !== 'not_submitted' ||
      confirmation.status.pending_id !== recovery.pendingId)) return;
  const status = await recoveryStatus(message, 'card');
  if (!status || version !== confirmationVersion || recovery.verifyMessage !== message ||
      ['audited', 'closed'].includes(recovery.status)) return;
  if (checkingWaitingCard) {
    if (!canCheckWaitingCard(recovery) || recoveryMessages.get(message.message_id) !== recovery) return;
    if (status.state === 'waiting') {
      clearCardVerification(recovery);
      recovery.waitingCheck = 'ready';
      recovery.status = 'waiting';
      return;
    }
    if (['blocked', 'superseded', 'missing', 'failed'].includes(status.state)) {
      clearCardVerification(recovery, true);
      recovery.waitingCheck = null;
      // Для отсутствующего сообщения нет pending_id, который можно закрыть через closeCard.
      showCardRecovery(message, status.state === 'missing' ? { state: 'closed' } : status);
      return;
    }
    if (status.state === 'pending') {
      if (!status.pending_id || !(status.card?.ttl_sec > 0) || cardRecoveries.has(status.pending_id)) return;
      getCardRecovery(message, status.pending_id);
      recovery.waitingCheck = null;
    }
  }
  const closed = ['expired', 'rejected', 'replaced'].includes(status.state);
  if (closureOnly && (!closed || resultStatuses.includes(recovery.status))) return;
  if (closed) {
    const card = $(`card-${recovery.pendingId}`);
    if (status.pending_id !== recovery.pendingId || recoveryMessages.get(message.message_id) !== recovery ||
        card?.classList.contains('done')) return;
    showCardRecovery(message, status);
    card?.querySelector('.btns')?.remove();
    return;
  }
  if (status.state === 'pending') {
    if (status.pending_id !== recovery.pendingId || !(status.card?.ttl_sec > 0) || latest() !== confirmation) return;
    clearCardVerification(recovery);
    recovery.status = null;
    recovery.verifiedCard = status.card;
    addCard(status.pending_id, status.card, message);
  } else if (status.state === 'missing') {
    closeCard(recovery.pendingId, 'missing');
    addMsg('sys', 'В этом сообщении карточки нет.');
  } else {
    showCardRecovery(message, { ...status, pending_id: recovery.pendingId });
  }
}

async function checkCardRecovery(recovery, retryConfirmation = true) {
  if (recovery.requests.size || ['audited', 'closed'].includes(recovery.status)) return;
  const request = {};
  recovery.requests.add(request);
  renderCardRecovery(recovery);
  const message = recovery.message;
  const version = confirmationVersion;
  const expectedPendingId = recovery.pendingId;
  let restoring;
  try {
    if (recovery.verifyMessage) {
      await verifyRecoveredCard(recovery, retryConfirmation);
      return;
    }
    const confirmation = confirmationTurns.get(message.message_id);
    if (recovery.status === 'processing' && confirmation) {
      await checkConfirmation(confirmation);
      recovery = recovery.mergedInto || recovery;
      if (recovery.verifyMessage) await verifyRecoveredCard(recovery);
      return;
    }
    const statusOnly = recovery.status === 'processing';
    if (!statusOnly && !resultStatuses.includes(recovery.status)) {
      restoring = recovery;
      restoringCards.add(restoring);
    }
    const result = statusOnly
      ? await recoveryStatus(message, 'card')
      : await requestCardRecovery(message).catch(error => {
        const current = restoring?.mergedInto || restoring;
        if (current && !current.pendingId && !['audited', 'closed'].includes(current.status)) {
          // Карточка могла сохраниться, даже если ответ на подготовку потерян.
          current.waitingCheck = 'waiting';
          attachCardVerification(current, current.sourceMessage || message, []);
        }
        throw error;
      });
    recovery = recovery.mergedInto || recovery;
    if (result?.state === 'ready_to_confirm' && (
      !result.retry_ref || !(result.card?.ttl_sec > 0) || result.pending_id !== expectedPendingId
    )) return;
    if (result?.pending_id) recovery = bindCardRecovery(message, result);
    if (recovery.status === 'audited' || recovery.status === 'closed') return;
    if (['pending', 'ready_to_confirm'].includes(result?.state) && result.card) {
      if (result.state === 'pending' && resultStatuses.includes(recovery.status)) return;
      const turns = [...confirmationTurns.values()].filter(turn =>
        !turn.retired && turn.message.session_id === message.session_id && (turn.pendingId
          ? turn.pendingId === recovery.pendingId
          : turn.version > version || !turn.recoveries.size || turn.recoveries.has(recovery)));
      const needsVerification = recovery.verifyMessage || version !== confirmationVersion || turns.length;
      if (result.state === 'ready_to_confirm' && needsVerification) return;
      if (needsVerification) {
        lockCardVerification(recovery, recovery.sourceMessage || message, turns);
        await verifyRecoveredCard(recovery);
      } else if (!['confirmed', 'unavailable'].includes(recovery.status)) {
        recovery.status = null;
        if (result.state === 'ready_to_confirm') {
          clearCardVerification(recovery);
          recovery.verifiedCard = result.card;
        }
        addCard(result.pending_id, result.card, recovery.message, result.retry_ref);
        if (result.state === 'ready_to_confirm') addMsg('sys', result.text);
      }
    } else if (result?.state === 'missing') {
      recovery.status = 'closed';
      addMsg('sys', result.text || 'В этом сообщении карточки нет.');
    } else if (restoring && result?.state === 'waiting' && recovery.verifyMessage && !recovery.pendingId) {
      recovery.waitingCheck = 'waiting';
    } else if (result) {
      if (result.audit_state || result.state === 'checking_result') addMsg('bot', result.text);
      showCardRecovery(message, { ...result, pending_id: recovery.pendingId });
    }
  } catch {
    addMsg('sys', 'Связь с сервером недоступна. Попробуйте проверить карточку ещё раз.');
  } finally {
    restoringCards.delete(restoring);
    recovery = recovery.mergedInto || recovery;
    recovery.requests.delete(request);
    renderCardRecovery(recovery);
    recheckWaitingCard(recovery);
  }
}

async function send(text) {
  const message = { session_id: sessionId, message_id: crypto.randomUUID(), message: text };
  const phrase = (text.toLowerCase().match(/[\p{L}\p{N}_]+/gu) || []).join(' ');
  const confirmation = confirmationPhrases.has(phrase)
    ? { message, streaming: true, recoveries: new Set(), version: ++confirmationVersion }
    : null;
  if (confirmation) {
    confirmationTurns.set(message.message_id, confirmation);
    const waitingCards = [...recoveryMessages.values()].filter(recovery => recovery.waitingCheck && !recovery.pendingId);
    for (const restoring of new Set([...restoringCards, ...waitingCards])) {
      const recovery = restoring.mergedInto || restoring;
      if (recovery.message.session_id === message.session_id &&
          ![...resultStatuses, 'audited', 'closed'].includes(recovery.status)) {
        if (recovery.waitingCheck) recovery.waitingCheck = 'waiting';
        lockCardVerification(recovery, recovery.sourceMessage || recovery.message, [confirmation]);
      }
    }
    for (const recovery of cardRecoveries.values()) {
      const card = $(`card-${recovery.pendingId}`);
      if (card && !card.classList.contains('done') && ![...resultStatuses, 'audited', 'closed'].includes(recovery.status)) {
        lockCardVerification(recovery, recovery.sourceMessage, [confirmation]);
      }
    }
  }
  addMsg('user', text);
  busy = true;
  $('send').disabled = true;
  let finished = false;
  let interrupted = false;
  let ticketDelivered = false;
  let ticketPending = false;
  let cardResolved = false;
  try {
    const r = await fetch(`${BACKEND}/api/chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(message),
    });
    if (!r.ok) throw new Error('Запрос чата не принят');
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
        const line = chunk.split('\n').find(l => l.startsWith('data: '));
        if (!line) continue;
        const event = JSON.parse(line.slice(6));
        if (event.type === 'done') finished = true;
        else if (event.code === 'ticket_pending') ticketPending = true;
        else {
          if (event.type === 'card' || event.code === 'card_failed') cardResolved = true;
          if (event.card_decision) {
            const decision = event.card_decision;
            cardResolved = !confirmation || decision.reconcile_only || Boolean(decision.audit_state) ||
              (!decision.pending && !['processing', 'not_submitted'].includes(decision.state));
            if (confirmation) {
              recordConfirmationTarget(confirmation, decision);
              if (cardResolved) confirmation.status = decision;
            }
          }
          if (event.type === 'reply' && Object.hasOwn(event, 'closed_card_id')) ticketDelivered = true;
          handleEvent(event, message);
        }
      }
    }
    interrupted = !finished;
  } catch {
    interrupted = true;
  } finally {
    if (confirmation) {
      confirmation.streaming = false;
      if (cardResolved) confirmationTurns.delete(message.message_id);
      for (const recovery of confirmation.recoveries) {
        renderCardRecovery(recovery);
        recheckWaitingCard(recovery);
      }
    }
    busy = false; $('send').disabled = false;
  }
  if (ticketPending && !ticketDelivered) showTicketRecovery(message, { state: 'pending' });
  if (!interrupted) {
    if (confirmation && !cardResolved) await recoverConfirmation(confirmation);
    return;
  }

  const checks = [];
  if (!cardResolved) {
    checks.push(confirmation ? recoverConfirmation(confirmation)
      : recoveryStatus(message, 'card').then(status => showCardRecovery(message, status)));
  }
  if (!ticketDelivered && !ticketPending) checks.push(recoveryStatus(message, 'ticket').then(status => showTicketRecovery(message, status)));
  const shown = await Promise.all(checks);
  if (!cardResolved && !ticketDelivered && !ticketPending && !shown.some(Boolean)) addMsg('sys', 'Ответ чата не получен.');
}

async function recoverConfirmation(turn) {
  const result = await checkConfirmation(turn);
  const recovery = cardRecoveries.get(turn.status?.pending_id);
  if (turn.status?.state === 'not_submitted' && recovery?.verifyMessage) await checkCardRecovery(recovery, false);
  return result?.shown;
}

function handleEvent(ev, message) {
  if (ev.type === 'plan') addMsg('sys', `план: ${ev.agents.join(' → ')}`);
  else if (ev.type === 'card') addCard(ev.pending_id, ev.card, message);
  else if (ev.type === 'reply') {
    closeCard(ev.closed_card_id);
    addMsg('bot', ev.text, ev.sources?.length ? `источники: ${ev.sources.join(', ')}` : null);
    if (ev.card_recovery) showCardRecovery(message, ev.card_recovery);
    if (ev.card_decision?.pending_id) {
      const decision = ev.card_decision;
      const card = $(`card-${decision.pending_id}`);
      const controls = card && cardDecisions.get(card);
      const recovery = decision.source_message_id ? { ...message, message_id: decision.source_message_id } : message;
      bindCardRecovery(message, decision);
      if (controls) {
        controls.applyDecision(decision, recovery);
      } else if (decision.audit_state || decision.state === 'confirmed'
                 || decision.reconcile_only || decision.state === 'checking_result') {
        showCardRecovery(recovery, { ...decision, text: ev.text });
      }
    }
  }
  else if (ev.type === 'error') addMsg('sys', `ошибка хода: ${ev.detail}`);
}

$('form').onsubmit = e => {
  e.preventDefault();
  if (busy || !sessionId) return;
  const text = $('text').value.trim();
  if (!text) return;
  $('text').value = '';
  send(text);
};
// Перезагрузка изолирует незавершённые ответы прежней сессии.
const selector = $('user');
const selectedLogin = new URLSearchParams(location.search).get('user');
if (Array.from(selector.options).some(option => option.value === selectedLogin)) {
  selector.value = selectedLogin;
}
selector.onchange = () => {
  const url = new URL(location.href);
  url.searchParams.set('user', selector.value);
  location.replace(url);
};
if (sessionId === null) openSession();
