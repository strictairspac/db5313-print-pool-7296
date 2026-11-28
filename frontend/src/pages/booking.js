import {heading, panel} from '../components/common/heading.js';
import {records} from '../components/common/records.js';
import {
  bookingReasonLabels, bookingStatusLabels, voucherStatusLabels
} from '../constants/workflow.js';
import {topic} from '../constants/project.js';
import {date, esc} from '../utils/dom.js';
import {submit} from '../hooks/submit.js';

const MODULE = topic.modules[4];

function voucherBadge(status) {
  return `<span class="status" data-state="${esc(status)}">${esc(voucherStatusLabels[status] || status)}</span>`;
}

function bookingBadge(status) {
  return `<span class="status" data-state="${esc(status)}">${esc(bookingStatusLabels[status] || status)}</span>`;
}

function voucherSection(state) {
  const isOperator = state.session.role === 'operator';
  const isReviewer = state.session.role === 'reviewer';
  const rows = state.vouchers.map(row => [
    esc(row.voucher_code),
    voucherBadge(row.status),
    esc(row.active_bookings),
    esc(row.active_connections),
    esc(row.created_by),
    esc(date(row.created_at)),
    (row.status === 'signed' && isReviewer)
      ? `<button class="secondary revoke" type="button" data-code="${esc(row.voucher_code)}">撤回凭证</button>`
      : esc(row.revoked_by || '—'),
  ]);
  const form = isOperator
    ? `<form id="voucher-form" class="stacked">
        <label>凭证号<input name="voucher_code" required maxlength="64" placeholder="RV-2026-0001" /></label>
        <label>凭证说明<input name="summary" required maxlength="300" placeholder="回放范围与签署依据" /></label>
        <div class="actions"><button>登记已签凭证</button></div>
      </form>`
    : '<p class="note">仅经办员可登记已签署的回放凭证。</p>';
  return panel('回放凭证', form +
    records(['凭证号', '状态', '生效预订', '生效连接', '登记人', '登记时间', '撤回'], rows, '暂无凭证。'));
}

function bookingForm(state) {
  if (state.session.role !== 'operator') {
    return panel('预订额外连接', '<p class="note">仅经办员可凭已签凭证提交连接预订。</p>');
  }
  const options = state.vouchers
    .filter(row => row.status === 'signed')
    .map(row => `<option value="${esc(row.voucher_code)}">${esc(row.voucher_code)}</option>`).join('');
  return panel('预订额外连接', `
    <form id="booking-form" class="stacked">
      <label>申请号<input name="request_no" required maxlength="64" placeholder="回执丢失时按原申请号重试" /></label>
      <label>回放凭证<select name="voucher_code" required>${options || '<option value="">暂无可用凭证</option>'}</select></label>
      <div class="field-grid">
        <label>起始时间<input name="start_time" type="datetime-local" step="1" required /></label>
        <label>结束时间<input name="end_time" type="datetime-local" step="1" required /></label>
      </div>
      <label>连接数<input name="connections" type="number" min="1" max="512" required /></label>
      <div class="actions"><button>提交预订申请</button></div>
    </form>`);
}

function lookupSection() {
  return panel('按申请号查询', `
    <form id="lookup-form" class="inline">
      <label>申请号<input name="request_no" required maxlength="64" placeholder="输入原申请号" /></label>
      <button class="secondary" type="submit">查询预订结果</button>
    </form>
    <div id="lookup-result" class="lookup"></div>`);
}

function capacitySection(state) {
  const cap = state.capacity;
  const isReviewer = state.session.role === 'reviewer';
  const form = isReviewer
    ? `<form id="capacity-form" class="inline">
        <label>扩容余量（条）<input name="headroom" type="number" min="0" max="100000" required value="${esc(cap.headroom)}" /></label>
        <button type="submit">更新余量</button>
      </form>`
    : `<p class="note">当前扩容余量：<strong>${esc(cap.headroom)}</strong> 条（值班复核员可调整）。</p>`;
  const meta = cap.updated_by ? `<p class="note">最近由 ${esc(cap.updated_by)} 于 ${esc(date(cap.updated_at))} 设定。</p>` : '';
  return panel('值班扩容余量', form + meta);
}

function bookingsSection(state) {
  const rows = state.bookings.map(row => [
    esc(row.request_no),
    esc(row.voucher_code || row.voucher_id),
    esc(date(row.start_time)),
    esc(date(row.end_time)),
    esc(row.connections),
    bookingBadge(row.status),
    esc(row.reason ? (bookingReasonLabels[row.reason] || row.reason) : '—'),
  ]);
  return panel('预订记录', records(
    ['申请号', '凭证', '起始时间', '结束时间', '连接数', '结果', '原因'], rows, '暂无预订申请。'));
}

export function bookingPage(state) {
  return `${heading(MODULE, '凭已签回放凭证预订额外连接，并发占用不超过值班扩容余量。')}
    <div class="booking-layout">
      ${voucherSection(state)}
      <div class="spread">${bookingForm(state)}${capacitySection(state)}</div>
      <div class="spread">${lookupSection()}${bookingsSection(state)}</div>
    </div>`;
}

export function bindBooking(api, refresh, fail) {
  submit('voucher-form', async data => {
    await api('/vouchers', {method: 'POST', data: Object.fromEntries(data)});
    await refresh();
  }, fail);

  submit('booking-form', async data => {
    const payload = Object.fromEntries(data);
    payload.connections = Number(payload.connections);
    // datetime-local 不带时区，按本地时间补成带偏移的 ISO 8601 文本。
    for (const key of ['start_time', 'end_time']) {
      if (payload[key]) payload[key] = new Date(payload[key]).toISOString();
    }
    const result = await api('/bookings', {method: 'POST', data: payload});
    await refresh();
    renderLookup(result);
  }, fail);

  submit('capacity-form', async data => {
    await api('/capacity', {method: 'PUT', data: {headroom: Number(data.get('headroom'))}});
    await refresh();
  }, fail);

  submit('lookup-form', async data => {
    const result = await api(`/bookings/${encodeURIComponent(data.get('request_no').trim())}`);
    renderLookup(result);
  }, fail);

  document.querySelectorAll('button.revoke').forEach(button => {
    button.addEventListener('click', async () => {
      try {
        await api(`/vouchers/${encodeURIComponent(button.dataset.code)}/revoke`, {method: 'POST'});
        await refresh();
      } catch (error) { fail(error); }
    });
  });
}

function renderLookup(row) {
  const box = document.getElementById('lookup-result');
  if (!box) return;
  const reason = row.reason ? (bookingReasonLabels[row.reason] || row.reason) : '—';
  box.innerHTML = `<dl>
    <dt>申请号</dt><dd>${esc(row.request_no)}</dd>
    <dt>凭证</dt><dd>${esc(row.voucher_code || row.voucher_id)}</dd>
    <dt>时段</dt><dd>${esc(date(row.start_time))} ～ ${esc(date(row.end_time))}</dd>
    <dt>连接数</dt><dd>${esc(row.connections)}</dd>
    <dt>结果</dt><dd>${bookingBadge(row.status)}（${esc(reason)}）</dd>
  </dl>`;
}
