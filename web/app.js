/* QueryMind workspace. Sample fixtures are illustrative and never sent to the API. */
'use strict';

const SAMPLES = {
  ecommerce: [
    {
      label: 'Top products', question: 'Which products bring in the most revenue?',
      sql: 'SELECT p.name AS product,\n       SUM(oi.quantity) AS units_sold,\n       SUM(oi.quantity * oi.unit_price) AS revenue\nFROM products AS p\nJOIN order_items AS oi ON oi.product_id = p.product_id\nGROUP BY p.product_id, p.name\nORDER BY revenue DESC\nLIMIT 5;',
      tables: ['products', 'order_items'], columns: ['product', 'units_sold', 'revenue'],
      rows: [['Studio Headphones', 148, 22185], ['Mechanical Keyboard', 126, 16367.40], ['4K Monitor', 42, 14658], ['Everyday Backpack', 193, 12525.70], ['Wireless Mouse', 214, 10678.60]],
    },
    {
      label: 'Top customers', question: 'Who are the top five customers by total spend?',
      sql: 'SELECT c.name AS customer, c.country,\n       COUNT(o.order_id) AS orders,\n       SUM(o.total_amount) AS total_spent\nFROM customers AS c\nJOIN orders AS o ON o.customer_id = c.customer_id\nGROUP BY c.customer_id, c.name, c.country\nORDER BY total_spent DESC\nLIMIT 5;',
      tables: ['customers', 'orders'], columns: ['customer', 'country', 'orders', 'total_spent'],
      rows: [['Alex Morgan', 'United States', 18, 3290.50], ['Sam Rivera', 'Canada', 14, 2864], ['Jordan Lee', 'Singapore', 11, 2140.25], ['Taylor Kim', 'South Korea', 9, 1830], ['Riley Patel', 'India', 8, 1595.80]],
    },
    {
      label: 'Low stock', question: 'Which products have fewer than 10 items in stock?',
      sql: 'SELECT name AS product, stock_quantity, price\nFROM products\nWHERE stock_quantity < 10\nORDER BY stock_quantity ASC\nLIMIT 100;',
      tables: ['products'], columns: ['product', 'stock_quantity', 'price'],
      rows: [['4K Monitor', 3, 349], ['Studio Headphones', 5, 149.90], ['Mechanical Keyboard', 8, 129.90]],
    },
  ],
  library: [
    {
      label: 'Popular books', question: 'Which books have been borrowed most often?',
      sql: 'SELECT b.title, b.author, COUNT(l.loan_id) AS times_borrowed\nFROM books AS b\nJOIN loans AS l ON l.book_id = b.book_id\nGROUP BY b.book_id, b.title, b.author\nORDER BY times_borrowed DESC\nLIMIT 5;',
      tables: ['books', 'loans'], columns: ['title', 'author', 'times_borrowed'],
      rows: [['1984', 'George Orwell', 42], ['The Hobbit', 'J. R. R. Tolkien', 37], ['Foundation', 'Isaac Asimov', 31], ['Animal Farm', 'George Orwell', 28], ['And Then There Were None', 'Agatha Christie', 24]],
    },
    {
      label: 'Overdue loans', question: 'Which members have overdue books?',
      sql: "SELECT m.name AS member, b.title, l.loan_date\nFROM loans AS l\nJOIN members AS m ON m.member_id = l.member_id\nJOIN books AS b ON b.book_id = l.book_id\nWHERE l.status = 'overdue'\nORDER BY l.loan_date\nLIMIT 100;",
      tables: ['loans', 'members', 'books'], columns: ['member', 'title', 'loan_date'],
      rows: [['Alex Morgan', 'Foundation', '2026-10-01'], ['Jordan Lee', 'The Hobbit', '2026-10-04'], ['Sam Rivera', '1984', '2026-10-06']],
    },
    {
      label: 'Unpaid fines', question: 'What are the unpaid fines for each member?',
      sql: 'SELECT m.name AS member, SUM(f.amount) AS unpaid_fines\nFROM fines AS f\nJOIN loans AS l ON l.loan_id = f.loan_id\nJOIN members AS m ON m.member_id = l.member_id\nWHERE f.paid = FALSE\nGROUP BY m.member_id, m.name\nORDER BY unpaid_fines DESC\nLIMIT 100;',
      tables: ['fines', 'loans', 'members'], columns: ['member', 'unpaid_fines'],
      rows: [['Jordan Lee', 12.50], ['Alex Morgan', 7], ['Sam Rivera', 3.50]],
    },
  ],
};

const $ = id => document.getElementById(id);
const state = {mode: 'live', schema: 'ecommerce', turns: [], busy: false};
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
let toastTimer;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, onClick, className = 'link-button') {
  const b = el('button', text, className);
  b.type = 'button';
  b.addEventListener('click', onClick);
  return b;
}

function notify(message) {
  clearTimeout(toastTimer);
  $('toast').textContent = message;
  $('toast').hidden = false;
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 3000);
}

function setBusy(busy) {
  state.busy = busy;
  ['send', 'schema', 'sample-mode', 'live-mode', 'new-chat'].forEach(id => { $(id).disabled = busy; });
  document.querySelectorAll('.examples button').forEach(b => { b.disabled = busy; });
}

function scrollDown() {
  window.scrollTo({top: document.body.scrollHeight, behavior: reducedMotion ? 'auto' : 'smooth'});
}

function sourceBody(extra = {}) {
  return JSON.stringify({schema_name: state.schema, database_url: $('database-url').value.trim() || undefined, ...extra});
}

async function postJson(path, body, signal) {
  const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', Accept: 'application/json'}, body, signal});
  const data = await response.json().catch(() => { throw new Error('The server sent an unexpected response. Check that `python app.py` is running.'); });
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (HTTP ${response.status}).`);
  return data;
}

// ── Connection ─────────────────────────────────────────────────────────────
async function checkHealth() {
  const setConnection = (text, cls) => { $('connection-text').textContent = text; $('connection').className = `connection ${cls}`; };
  try {
    const response = await fetch('/health', {headers: {Accept: 'application/json'}});
    if (!response.ok) throw new Error();
    const data = await response.json();
    const provider = data.provider ? data.provider.charAt(0).toUpperCase() + data.provider.slice(1) : 'a hosted API';
    $('llm-location').textContent = data.local_llm ? 'The model runs on this machine, so nothing leaves it.' : `The model runs on ${provider}.`;
    if (data.live_configured === false) { setConnection('No API key', 'offline'); return 'Live questions need GROQ_API_KEY. Add it to .env and restart.'; }
    setConnection(data.local_llm ? 'Local model' : 'Connected', 'ok');
    return '';
  } catch {
    setConnection('Offline', 'offline');
    return 'The QueryMind server is not reachable. Start it with `python app.py`, or switch to Sample.';
  }
}

// ── Thread ─────────────────────────────────────────────────────────────────
function renderWelcome(note = '') {
  $('welcome').hidden = state.turns.length > 0 || $('thread').querySelector('.msg') !== null;
  $('examples').replaceChildren(...(SAMPLES[state.schema] || []).map(sample => button(sample.question, () => ask(sample.question), '')));
  $('welcome').querySelector('.setup-note')?.remove();
  if (note) $('welcome').append(el('p', note, 'hint setup-note'));
}

function addMessage(kind) {
  $('welcome').hidden = true;
  const box = el('article', undefined, `msg msg-${kind}`);
  $('thread').append(box);
  return box;
}

function newChat() {
  state.turns = [];
  $('thread').querySelectorAll('.msg').forEach(node => node.remove());
  checkHealth().then(note => renderWelcome(state.mode === 'live' ? note : ''));
  renderWelcome();
  $('question').focus();
}

function displayValue(value) {
  if (value === null || value === undefined) return 'NULL';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

function tableData(result) {
  const rows = result.rows || [];
  const columns = result.columns?.length ? result.columns : rows.length && !Array.isArray(rows[0]) ? Object.keys(rows[0]) : [];
  return {columns, rows: rows.map(row => Array.isArray(row) ? row : columns.map(key => row[key]))};
}

function buildTable({columns, rows}) {
  const table = el('table');
  const head = el('tr');
  columns.forEach(name => { const th = el('th', name); th.scope = 'col'; head.append(th); });
  const thead = el('thead'); thead.append(head);
  const tbody = el('tbody');
  rows.forEach(row => {
    const tr = el('tr');
    row.forEach(value => { const td = el('td', displayValue(value), value == null ? 'null-value' : ''); td.title = displayValue(value); tr.append(td); });
    tbody.append(tr);
  });
  table.append(thead, tbody);
  const wrap = el('div', undefined, 'table-wrap');
  wrap.append(table);
  return wrap;
}

function highlightSql(sql) {
  // Text nodes only: SQL and data never become HTML.
  const fragment = document.createDocumentFragment();
  const pattern = /('(?:''|[^'])*')|\b(SELECT|FROM|JOIN|LEFT|RIGHT|INNER|OUTER|ON|AS|WHERE|AND|OR|GROUP|BY|ORDER|DESC|ASC|LIMIT|COUNT|SUM|AVG|MIN|MAX|ROUND|DISTINCT|HAVING|WITH|IS|NULL|FALSE|TRUE|NOT|IN|CASE|WHEN|THEN|ELSE|END)\b|\b(\d+(?:\.\d+)?)\b/gi;
  let offset = 0;
  for (const match of sql.matchAll(pattern)) {
    fragment.append(document.createTextNode(sql.slice(offset, match.index)));
    fragment.append(el('span', match[0], match[1] ? 'sql-string' : match[2] ? 'sql-keyword' : 'sql-number'));
    offset = match.index + match[0].length;
  }
  fragment.append(document.createTextNode(sql.slice(offset)));
  return fragment;
}

function sqlBlock(sql, dialect) {
  const details = el('details', undefined, 'sql');
  details.append(el('summary', `Show SQL (${dialect === 'postgresql' ? 'PostgreSQL' : 'SQLite'})`));
  const pre = el('pre'); const code = el('code'); code.append(highlightSql(sql)); pre.append(code);
  details.append(pre);
  return details;
}

function csvCell(value) {
  if (value == null) return '""';
  let text = displayValue(value);
  if (typeof value === 'string' && /^[\s]*[=+\-@]|^[\t\r\n]/.test(text)) text = "'" + text;  // stop spreadsheet formulas
  return '"' + text.replace(/"/g, '""') + '"';
}

function exportCsv(data) {
  const csv = [data.columns, ...data.rows].map(row => row.map(csvCell).join(',')).join('\r\n');
  const link = el('a');
  link.href = URL.createObjectURL(new Blob([csv], {type: 'text/csv;charset=utf-8'}));
  link.download = `querymind-${state.schema}.csv`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

async function sendFeedback(result, helpful, yes, no) {
  try {
    const data = await postJson('/feedback', sourceBody({question: result.question, sql: result.sql, helpful}));
    yes.setAttribute('aria-pressed', String(helpful));
    no.setAttribute('aria-pressed', String(!helpful));
    notify(helpful ? `Remembered. Similar questions will reuse this query (${data.examples} saved).` : 'Got it. This query won\'t be reused.');
  } catch (error) { notify(error.message); }
}

function renderAnswer(box, result) {
  box.replaceChildren();
  if (result.clarification) {
    box.append(el('p', 'One detail first', 'clarify-label'), el('p', result.clarification), el('p', 'Reply below and I\'ll answer.', 'note'));
    return;
  }
  if (!result.success) {
    box.classList.add('error');
    box.append(el('p', result.error_message || 'The question could not be answered. Try rephrasing it.'));
    if (result.sql) box.append(sqlBlock(result.sql, result.dialect));
    return;
  }
  if (result.explanation) box.append(el('p', result.explanation));
  const data = tableData(result);
  box.append(data.rows.length ? buildTable(data) : el('p', 'The query ran and returned no rows.', 'empty-rows'));

  const facts = [`${data.rows.length} row${data.rows.length === 1 ? '' : 's'}`];
  if (result.sample) facts.push('prepared sample');
  else {
    facts.push(`${(result.latency_ms / 1000).toFixed(1)} s`);
    if (result.correction_applied) facts.push(`self-corrected after ${result.attempts - 1} failed attempt${result.attempts === 2 ? '' : 's'}`);
    if (result.examples_used) facts.push(`used ${result.examples_used} saved example${result.examples_used === 1 ? '' : 's'}`);
    if (result.private) facts.push('private mode');
  }
  const actions = el('div', undefined, 'msg-actions');
  actions.append(
    button('Copy SQL', async () => { try { await navigator.clipboard.writeText(result.sql); notify('SQL copied.'); } catch { notify('Clipboard is unavailable. Open "Show SQL" to select it.'); } }),
    button('Export CSV', () => exportCsv(data)),
  );
  if (result.standalone) {  // follow-ups depend on earlier turns, so only standalone answers are saved as examples
    const yes = button('Correct', () => sendFeedback(result, true, yes, no));
    const no = button('Wrong', () => sendFeedback(result, false, yes, no));
    yes.setAttribute('aria-pressed', 'false'); no.setAttribute('aria-pressed', 'false');
    actions.append(el('span', undefined, 'divider'), yes, no);
  }
  const meta = el('div', undefined, 'msg-meta');
  meta.append(el('span', facts.join(', ')), actions);
  box.append(meta, sqlBlock(result.sql, result.dialect));
}

async function ask(question) {
  question = question.trim();
  if (!question || state.busy) return;
  addMessage('user').append(el('p', question));
  const box = addMessage('bot');

  if (state.mode === 'sample') {
    const normalize = v => v.toLowerCase().replace(/[?.!]+$/, '').trim();
    const sample = (SAMPLES[state.schema] || []).find(item => normalize(item.question) === normalize(question));
    if (sample) {
      renderAnswer(box, {success: true, sample: true, sql: sample.sql, columns: sample.columns, rows: sample.rows,
        explanation: 'This is a prepared example answer. Switch to Live to run questions against the real database.'});
    } else {
      box.append(el('p', 'Sample mode only answers the example questions.'),
        button('Switch to Live and ask this', () => { const asked = box.previousElementSibling; setMode('live', false); box.remove(); asked?.remove(); ask(question); }, 'secondary-button'));
    }
    scrollDown();
    return;
  }

  setBusy(true);
  const started = Date.now();
  const thinking = el('p', 'Reading the schema and writing SQL…', 'thinking');
  box.append(thinking);
  const ticker = setInterval(() => { thinking.textContent = `Reading the schema and writing SQL… ${Math.round((Date.now() - started) / 1000)} s`; }, 1000);
  scrollDown();
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 120000);
  const history = state.turns.slice(-6);
  try {
    const result = await postJson('/query', sourceBody({question, max_attempts: 3, private: $('private-mode').checked, history}), controller.signal);
    renderAnswer(box, {...result, question, standalone: history.length === 0});
    if (result.success) state.turns.push({question, sql: result.sql});
    else if (result.clarification) state.turns.push({question, clarification: result.clarification});
  } catch (error) {
    box.replaceChildren(el('p', error.name === 'AbortError' ? 'Stopped waiting after two minutes. The server may still be working; try again shortly.' : error.message));
    box.classList.add('error');
  } finally {
    clearInterval(ticker);
    clearTimeout(timeout);
    setBusy(false);
    scrollDown();
    $('question').focus();
  }
}

function setMode(mode, reset = true) {
  state.mode = mode;
  $('sample-mode').setAttribute('aria-pressed', String(mode === 'sample'));
  $('live-mode').setAttribute('aria-pressed', String(mode === 'live'));
  $('question').placeholder = mode === 'sample' ? 'Pick an example, or switch to Live to ask anything' : 'Ask a question about your data';
  if (reset) newChat();
}

// ── Settings ───────────────────────────────────────────────────────────────
async function loadGlossary() {
  try { $('glossary-text').value = (await postJson('/glossary', sourceBody())).text || ''; $('glossary-status').textContent = ''; }
  catch (error) { $('glossary-status').textContent = error.message; }
}

async function loadAccuracy() {
  const tbody = $('accuracy-table').querySelector('tbody');
  try {
    const response = await fetch('/eval', {headers: {Accept: 'application/json'}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'No accuracy report yet.');
    const pct = value => `${Math.round(value * 100)}%`;
    $('accuracy-summary').textContent = `Accuracy: ${pct(data.accuracy)} of ${data.cases - (data.api_errors || 0)} test questions`;
    $('accuracy-meta').textContent = `Last run ${data.run_at} with ${data.model}.`;
    $('accuracy-stats').textContent = `Right on the first try: ${pct(data.first_attempt_accuracy)}. Fixed by self-correction: ${data.rescued_by_correction}. Average time: ${(data.avg_latency_ms / 1000).toFixed(1)} s.${data.api_errors ? ` API errors, not scored: ${data.api_errors}.` : ''}`;
    tbody.replaceChildren(...data.results.map(row => {
      const tr = el('tr');
      tr.append(el('td', row.passed ? 'Pass' : row.api_error ? 'API error' : 'Fail', row.passed ? 'pass' : 'fail'), el('td', row.schema), el('td', row.question));
      tr.title = row.error || row.sql;
      return tr;
    }));
  } catch (error) {
    $('accuracy-stats').textContent = error.message === 'Failed to fetch' ? 'Start the server to see the accuracy report.' : error.message;
    tbody.replaceChildren();
  }
}

function applyTheme(theme) {
  if (theme === 'system') delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = theme;
  document.querySelectorAll('[data-theme-choice]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.themeChoice === theme)));
  try { theme === 'system' ? localStorage.removeItem('qm-theme') : localStorage.setItem('qm-theme', theme); } catch {}
}

// ── Wiring ─────────────────────────────────────────────────────────────────
$('composer').addEventListener('submit', event => {
  event.preventDefault();
  const question = $('question').value;
  $('question').value = '';
  $('question').style.height = '';
  ask(question);
});
$('question').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); $('composer').requestSubmit(); }
});
$('question').addEventListener('input', () => {
  $('question').style.height = 'auto';
  $('question').style.height = `${$('question').scrollHeight}px`;
});
$('sample-mode').addEventListener('click', () => setMode('sample'));
$('live-mode').addEventListener('click', () => setMode('live'));
$('new-chat').addEventListener('click', newChat);
$('schema').addEventListener('change', () => { state.schema = $('schema').value; newChat(); });
$('open-settings').addEventListener('click', () => { loadGlossary(); loadAccuracy(); $('settings').showModal(); });
$('database-url').addEventListener('change', () => { newChat(); loadGlossary(); });  // context belongs to one database
$('save-glossary').addEventListener('click', async () => {
  try { await postJson('/glossary', sourceBody({text: $('glossary-text').value})); $('glossary-status').textContent = 'Saved.'; }
  catch (error) { $('glossary-status').textContent = error.message; }
});
document.querySelectorAll('[data-theme-choice]').forEach(b => b.addEventListener('click', () => applyTheme(b.dataset.themeChoice)));

applyTheme(document.documentElement.dataset.theme || 'system');
setMode('live');
