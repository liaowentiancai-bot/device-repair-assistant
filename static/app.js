const $ = (id) => document.getElementById(id);
const apiPrefix = "/api/v1";
const labels = {
  employee: "员工", technician: "维修员", supervisor: "主管",
  operational: "可用", fault_reported: "已报故障", under_maintenance: "维修中",
  out_of_service: "停用待核查", retired: "已退役",
  draft: "草稿", published: "已发布", archived: "已归档",
  submitted: "待指派", assigned: "待开工", in_progress: "维修中",
  resolved: "待验收", closed: "已关闭", cancelled: "已撤销",
  create: "提交报修", assign: "指派", reassign: "改派", start: "开工", resolve: "提交维修结论",
  reject_resolution: "驳回验收", close: "验收并关闭", cancel: "撤销",
  take_out_of_service: "停用", restore: "恢复可用", retire: "退役",
  publish: "发布", archive: "归档",
};
const orderStatuses = ["submitted", "assigned", "in_progress", "resolved", "closed", "cancelled"];
const orderActions = {
  employee: { submitted: ["cancel"] },
  technician: { assigned: ["start"], in_progress: ["resolve"] },
  supervisor: {
    submitted: ["assign", "cancel"],
    assigned: ["reassign", "cancel"],
    in_progress: ["reassign"],
    resolved: ["reject_resolution", "close"],
  },
};
const lookupModes = {
  exact: { field: "code-field", input: "alarm-code", parameter: "alarm_code", button: "查询手册" },
  description: { field: "description-field", input: "search-description", parameter: "description", button: "查询手册" },
  ask: { field: "question-field", input: "lookup-question", parameter: "question", button: "提交问题" },
};
const answerLabels = {
  exact: "手册直查", answered: "已引用手册条目", insufficient: "资料不足",
  clarify: "需要核对输入", model_unavailable: "本地模型不可用",
};
const retrievalStrategies = ["lexical", "vector", "hybrid"];
const strategyLabels = { lexical: "词法", vector: "向量", hybrid: "混合", exact: "报警码直查", guard: "范围校验" };
const fallbackLabels = {
  embedding_unconfigured: "未配置向量模型，已改用词法检索。",
  embedding_unavailable: "向量服务暂不可用，已改用词法检索。",
};
const agentStatusLabels = {
  completed: "已完成", clarify: "需要核对输入", insufficient: "资料不足",
  model_unavailable: "本地模型不可用", needs_selection: "需要选择报警码", step_limit: "已达步骤上限",
};
const agentToolLabels = {
  resolve_device: "核对设备", check_active_order: "检查活动工单", retrieve: "检索手册",
  answer_from_evidence: "按手册证据回答", draft_from_alarm: "生成报修草稿",
};
const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });
const maxPdfBytes = 25 * 1024 * 1024;
const maxImportPages = 40;

let token = null;
let account = null;
let session = 0;
let devices = [];
let technicians = [];
let devicesLoading = false;
let deviceRequest = 0;
let selection = null;
let activeDraft = null;
let draftBusy = false;
let orderPage = 1;
let ordersRequest = 0;
let inventoryPage = 1;
let catalogPage = 1;
let retrievalBusy = false;
let manualsLoading = false;
let lookupStream = null;
let agentStream = null;
let activeThread = null;
let liveRepair = null;
let threadRequest = 0;
let threadLoading = false;
let draftDecision = false;
const pendingKeys = new Map();
const pdfObjectUrls = new Set();
let pendingImport = null;

function element(tag, className = "", label = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = label;
  return node;
}

function button(label, onClick) {
  const control = element("button", "button secondary compact", label);
  control.type = "button";
  control.addEventListener("click", onClick);
  return control;
}

function notice(target, message = "", tone = "info") {
  target.textContent = message;
  target.dataset.tone = tone;
  target.hidden = !message;
}

function showError(target, error) {
  if (error.code !== "session_changed") notice(target, error.message, error.code === "stream_stopped" ? "info" : "error");
}

function changedSession() {
  return Object.assign(new Error("登录状态已变化。"), { code: "session_changed" });
}

async function api(path, { method = "GET", body, key, login = false, pdf = false } = {}) {
  if (!login && !token) throw changedSession();
  const currentSession = session;
  const multipart = body instanceof FormData;
  const headers = { Accept: pdf ? "application/pdf" : "application/json" };
  if (token && !login) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined && !multipart) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  let response;
  try {
    response = await fetch(apiPrefix + path, {
      method,
      headers,
      body: multipart ? body : JSON.stringify(body),
      cache: "no-store",
      redirect: pdf ? "error" : "follow",
    });
  } catch {
    if (session !== currentSession) throw changedSession();
    throw new Error("无法连接到服务。请检查连接后重试。");
  }
  if (pdf && response.ok) {
    const document = await response.blob();
    if (session !== currentSession) throw changedSession();
    if (document.type.split(";")[0] !== "application/pdf" || !document.size) {
      throw new Error("服务未返回可打开的 PDF。");
    }
    return document;
  }
  const content = await response.json().catch(() => null);
  if (session !== currentSession) throw changedSession();
  if (response.status === 401 && !login) {
    signOut("登录已失效，请重新登录。");
    throw changedSession();
  }
  if (!response.ok) {
    const detail = content?.error?.details?.[0];
    const message = content?.error?.message || `请求失败（HTTP ${response.status}）。`;
    throw Object.assign(new Error(detail ? `${message} ${detail.field}：${detail.reason}` : message), {
      code: content?.error?.code,
      status: response.status,
    });
  }
  if (content === null) throw new Error("服务返回了无法读取的数据，请重试。");
  return content;
}

async function streamApi(path, body, controller, onEvent) {
  if (!token) throw changedSession();
  const currentSession = session;
  let reader;
  try {
    const response = await fetch(apiPrefix + path, {
      method: "POST",
      headers: { Accept: "text/event-stream", "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });
    if (session !== currentSession) throw changedSession();
    if (response.status === 401) {
      signOut("登录已失效，请重新登录。");
      throw changedSession();
    }
    if (!response.ok) {
      const result = await response.json().catch(() => null);
      throw Object.assign(new Error(result?.error?.message || `请求失败（HTTP ${response.status}）。`), {
        code: result?.error?.code, status: response.status,
      });
    }
    if (!response.body || !response.headers.get("Content-Type")?.startsWith("text/event-stream")) {
      throw new Error("服务未返回事件流。");
    }
    reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let final = null;
    let completed = false;
    while (!completed) {
      const part = await reader.read();
      if (session !== currentSession) throw changedSession();
      if (part.done) break;
      buffer += decoder.decode(part.value, { stream: true });
      if (buffer.length > 1024 * 1024) throw new Error("事件数据超过大小限制。");
      let boundary;
      while ((boundary = /\r?\n\r?\n/.exec(buffer)) !== null) {
        const frame = buffer.slice(0, boundary.index);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        let type = "message";
        const lines = [];
        for (const line of frame.split(/\r?\n/)) {
          if (line.startsWith("event:")) type = line.slice(6).trim();
          if (line.startsWith("data:")) lines.push(line.slice(5).replace(/^ /, ""));
        }
        if (!lines.length) continue;
        const data = JSON.parse(lines.join("\n"));
        if (type === "error") {
          throw Object.assign(new Error(data.error?.message || "生成中断，请重试。"), { code: data.error?.code });
        }
        if (type === "final") final = data;
        else if (type === "done") {
          completed = data.ok === true;
          break;
        } else {
          onEvent(type, data);
        }
      }
    }
    if (!completed || !final) throw new Error("连接已中断，请查看已保存的对话或重试。");
    return final;
  } catch (error) {
    if (session !== currentSession) throw changedSession();
    if (controller.signal.aborted) throw Object.assign(new Error("已停止生成。"), { code: "stream_stopped" });
    if (error instanceof TypeError || error instanceof SyntaxError) {
      throw new Error("事件流连接中断，请查看已保存的对话或重试。");
    }
    throw error;
  } finally {
    if (reader) {
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }
}

function streamPreview(container, feedback) {
  const label = element("div", "order-meta", "生成预览 · 引文待核验");
  const paragraph = element("p", "answer-text stream-text");
  const phases = {
    checking_device: "正在检查设备和工单状态…",
    retrieving: "正在检索所选手册…",
    generating: "正在根据检索证据生成回答…",
    drafting: "正在整理工单草稿…",
  };
  return (type, data) => {
    if (type === "progress" && phases[data.phase]) notice(feedback, phases[data.phase]);
    if (type === "retrieval") notice(feedback, "检索已完成，正在整理结果。");
    if (type === "text_delta" && data.provisional === true && typeof data.text === "string") {
      if (container.hidden) {
        container.replaceChildren(label, paragraph);
        container.hidden = false;
      }
      paragraph.append(document.createTextNode(data.text));
    }
    if (type === "citations") notice(feedback, "引文已核验，正在整理最终结果。");
  };
}

function requestKey() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function command(path, body, method = "POST", retrySlot) {
  const fingerprint = JSON.stringify([method, path, body]);
  let key = pendingKeys.get(fingerprint);
  if (!key && retrySlot) {
    try { key = sessionStorage.getItem(retrySlot); } catch { /* The in-memory retry key still works. */ }
  }
  key ||= requestKey();
  pendingKeys.set(fingerprint, key);
  if (retrySlot) {
    try { sessionStorage.setItem(retrySlot, key); } catch { /* Storage can be disabled by the browser. */ }
  }
  const result = await api(path, { method, body, key });
  pendingKeys.delete(fingerprint);
  if (retrySlot) {
    try { sessionStorage.removeItem(retrySlot); } catch { /* Storage can be disabled by the browser. */ }
  }
  return result;
}

function dataFrom(form) {
  return Object.fromEntries(Array.from(new FormData(form), ([name, value]) => [name, value.trim()]));
}

function field(label, control) {
  const wrapper = element("label", "field managed-field", label);
  wrapper.append(control);
  return wrapper;
}

function stamp(value) {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : dateFormat.format(date);
}

function sourceLink(label, href) {
  const link = element("a", "", label);
  link.href = href;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function pdfSourceLink(url) {
  const action = element("span", "source-action");
  const label = "查看 PDF 原文";
  const open = element("button", "source-button", label);
  open.type = "button";
  const feedback = element("span", "source-feedback");
  feedback.setAttribute("role", "status");
  action.append(open, feedback);
  open.addEventListener("click", async () => {
    open.disabled = true;
    feedback.textContent = "正在加载 PDF…";
    const viewer = window.open("about:blank", "_blank");
    if (viewer) {
      viewer.opener = null;
      viewer.document.title = "正在加载 PDF";
      viewer.document.body.textContent = "正在加载 PDF 原文…";
    }
    try {
      const document = await api(url.pathname.slice(apiPrefix.length), { pdf: true });
      const objectUrl = URL.createObjectURL(document);
      pdfObjectUrls.add(objectUrl);
      const href = objectUrl + url.hash;
      if (viewer && !viewer.closed) {
        viewer.location.replace(href);
        feedback.textContent = "";
      } else {
        open.replaceWith(sourceLink(label, href));
        feedback.textContent = "原文已就绪。点击链接打开。";
      }
    } catch (error) {
      if (viewer && !viewer.closed) viewer.close();
      if (error.code !== "session_changed") feedback.textContent = error.message;
    } finally {
      open.disabled = false;
    }
  });
  return action;
}

function sourceLine(source) {
  const parts = [source.title, `版本 ${source.version}`];
  if (source.page) parts.push(`第 ${source.page} 页`);
  const line = element("p", "source", parts.join(" · "));
  let url;
  try {
    url = new URL(source.url, location.origin);
  } catch {
    return line;
  }
  if (url.username || url.password) return line;
  const localPdf = url.origin === location.origin && !url.search
    && /^\/api\/v1\/manuals\/[a-z0-9][a-z0-9_-]{0,79}\/pdf$/.test(url.pathname)
    && (!url.hash || /^#page=[1-9]\d*$/.test(url.hash));
  if (localPdf) {
    line.append(" · ", pdfSourceLink(url));
  } else if (typeof source.url === "string" && /^https:\/\//i.test(source.url) && url.protocol === "https:") {
    line.append(" · ", sourceLink("查看官方原文", url.href));
  }
  return line;
}

function paging(container, current, load) {
  const count = Math.ceil(current.total / current.page_size);
  const previous = button("上一页", () => load(current.page - 1));
  const next = button("下一页", () => load(current.page + 1));
  previous.disabled = current.page <= 1;
  next.disabled = current.page >= count;
  container.replaceChildren(previous, element("span", "order-meta", `第 ${current.page} 页 · 共 ${current.total} 条`), next);
  container.hidden = count < 2 && current.page === 1;
}

async function fetchPages(path, filters = {}) {
  const entries = [];
  for (let page = 1; page <= 10000; page += 1) {
    const query = new URLSearchParams({ ...filters, page, page_size: 100 });
    const result = await api(`${path}?${query}`);
    entries.push(...result.items);
    if (page * result.page_size >= result.total) return entries;
  }
  return entries;
}

function resetReport() {
  selection = null;
  activeDraft = null;
  draftBusy = false;
  $("draft-form").reset();
  $("work-order-form").reset();
  $("draft-workspace").hidden = true;
  $("draft-empty").hidden = false;
  $("draft-state").hidden = true;
  $("selected-alarm").replaceChildren();
  $("submit-order").textContent = "确认并保存工单";
  notice($("draft-notice"));
  updateDraftControls();
}

function signOut(message = "") {
  session += 1;
  lookupStream?.abort();
  agentStream?.abort();
  lookupStream = agentStream = null;
  $("lookup-stop").hidden = $("agent-stop").hidden = true;
  activeThread = null;
  liveRepair = null;
  draftDecision = false;
  threadLoading = false;
  devicesLoading = false;
  deviceRequest += 1;
  threadRequest += 1;
  $("agent-form").reset();
  $("agent-button").textContent = "发送";
  $("agent-device").replaceChildren(new Option("正在加载设备…", ""));
  $("agent-thread").replaceChildren(new Option("新对话", ""));
  notice($("agent-notice"));
  clearRetrievalResult("agent-results");
  clearRetrievalResult("agent-preview");
  token = null;
  account = null;
  devices = [];
  technicians = [];
  pendingKeys.clear();
  pendingImport = null;
  for (const url of pdfObjectUrls) URL.revokeObjectURL(url);
  pdfObjectUrls.clear();
  resetReport();
  clearLookup();
  retrievalBusy = false;
  manualsLoading = false;
  $("retrieval-agent-form").reset();
  $("retrieval-manual").replaceChildren(new Option("等待加载手册…", ""));
  $("compare-button").textContent = "对比三种检索";
  clearComparison();
  syncRetrievalControls();
  syncAgentControls();
  for (const id of ["order-list", "selected-order", "inventory-list", "catalog-list", "manual", "order-device"]) {
    $(id).replaceChildren();
  }
  for (const id of ["orders-notice", "inventory-notice", "catalog-notice", "pdf-import-notice"]) notice($(id));
  for (const id of ["orders-pagination", "inventory-pagination", "catalog-pagination", "orders-empty", "selected-order"]) $(id).hidden = true;
  for (const id of ["navigation", "session-controls", "authenticated-panel"]) $(id).hidden = true;
  for (const id of ["lookup-form", "order-filters", "device-form", "manual-form", "pdf-import-form"]) $(id).reset();
  renderImportPreview();
  $("pdf-import-button").disabled = false;
  $("pdf-import-button").textContent = "导入为手册草稿";
  $("lookup-modes").disabled = false;
  syncLookupMode();
  orderPage = 1;
  inventoryPage = 1;
  catalogPage = 1;
  $("login-form").reset();
  $("login-panel").hidden = false;
  notice($("login-notice"), message, message ? "error" : "info");
  $("username").focus();
}

$("logout").addEventListener("click", () => signOut());
$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("button");
  submit.disabled = true;
  const body = { username: $("username").value.trim(), password: $("password").value };
  notice($("login-notice"));
  try {
    const response = await api("/auth/login", { method: "POST", body, login: true });
    token = response.access_token;
    account = await api("/me");
    $("account-name").textContent = `${account.display_name} · ${labels[account.role]}`;
    const supervisor = account.role === "supervisor";
    $("draft-panel").hidden = account.role === "technician";
    $("workspace-grid").classList.toggle("workspace-single", account.role === "technician");
    for (const id of ["inventory", "catalog", "inventory-link", "catalog-link"]) $(id).hidden = !supervisor;
    for (const id of ["navigation", "session-controls", "authenticated-panel"]) $(id).hidden = false;
    $("login-panel").hidden = true;
    form.reset();
    $("main").focus();
    void loadManuals();
    void loadOrders();
    void loadReportDevices();
    if (supervisor) {
      void loadInventory();
      void loadCatalog();
    }
  } catch (error) {
    token = null;
    showError($("login-notice"), error);
  } finally {
    submit.disabled = false;
  }
});

function clearLookup() {
  $("results").replaceChildren();
  $("results").hidden = true;
  $("lookup-answer").replaceChildren();
  $("lookup-answer").hidden = true;
  notice($("lookup-notice"));
}

function syncLookupMode() {
  const selected = $("lookup-form").elements.mode.value;
  for (const [key, mode] of Object.entries(lookupModes)) {
    const active = key === selected;
    $(mode.field).hidden = !active;
    $(mode.input).disabled = !active;
    $(mode.input).required = active;
    $(mode.input).readOnly = false;
  }
  $("lookup-button").textContent = lookupModes[selected].button;
  clearLookup();
}

$("lookup-modes").addEventListener("change", syncLookupMode);
$("manual").addEventListener("change", clearLookup);
$("alarm-code").addEventListener("input", clearLookup);
$("search-description").addEventListener("input", clearLookup);
$("lookup-question").addEventListener("input", clearLookup);

async function loadManuals() {
  const select = $("manual");
  const retrievalSelect = $("retrieval-manual");
  const previous = select.value;
  const retrievalPrevious = retrievalSelect.value;
  const currentSession = session;
  select.disabled = true;
  $("lookup-button").disabled = true;
  manualsLoading = true;
  syncRetrievalControls();
  try {
    const manuals = await fetchPages("/manuals", { status: "published" });
    const options = () => manuals.map((manual) => new Option(
      `${manual.model} · ${manual.title} · ${manual.version}`, manual.id,
    ));
    select.replaceChildren(...options());
    retrievalSelect.replaceChildren(...options());
    if (!manuals.length) {
      select.append(new Option("暂无手册", ""));
      retrievalSelect.append(new Option("暂无手册", ""));
      notice($("lookup-notice"), "当前没有已发布的设备手册。");
      clearComparison();
      notice($("retrieval-agent-notice"), "当前没有已发布的设备手册。");
      return;
    }
    if (manuals.some((manual) => manual.id === previous)) select.value = previous;
    retrievalSelect.value = manuals.some((manual) => manual.id === retrievalPrevious) ? retrievalPrevious : select.value;
    if (retrievalSelect.value !== retrievalPrevious) clearComparison();
    select.disabled = false;
    $("lookup-button").disabled = false;
  } catch (error) {
    showError($("lookup-notice"), error);
    showError($("retrieval-agent-notice"), error);
  } finally {
    if (currentSession === session) {
      manualsLoading = false;
      syncRetrievalControls();
    }
  }
}

function renderMatch(manualId, match, quote, allowReport = true) {
  const card = element("li", "result-card");
  card.append(element("h3", "code", match.code), element("p", "", match.summary));
  const excerpt = match.excerpt || match.source.excerpt;
  if (quote) {
    card.append(element("blockquote", "excerpt answer-quote", quote));
  } else if (excerpt) {
    card.append(element("p", "excerpt", `手册条目　${excerpt}`));
  }
  card.append(sourceLine(match.source));
  if (allowReport && account.role !== "technician") {
    card.append(button("用于工单", () => openReport({ manualId, match })));
  }
  return card;
}

function renderAnswer(manualId, result, answer = $("lookup-answer"), allowReport = true) {
  answer.dataset.status = result.status;
  const meta = element("div", "answer-meta");
  meta.append(element("span", "state", answerLabels[result.status]));
  if (result.model) meta.append(element("span", "order-meta", result.model));
  answer.replaceChildren(meta, element("p", "answer-text", result.answer));
  if (result.sources.length) {
    const heading = result.status === "answered" ? "引用原文" : result.status === "exact" ? "手册来源" : "检索候选";
    const entries = element("ul", "results");
    for (const [index, match] of result.sources.entries()) {
      entries.append(renderMatch(manualId, match, result.quotes?.[index], allowReport));
    }
    answer.append(element("h3", "", heading), entries);
  }
  answer.hidden = false;
}

$("lookup-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const control = $("lookup-button");
  const manualId = $("manual").value;
  const selected = event.currentTarget.elements.mode.value;
  const mode = lookupModes[selected];
  const input = $(mode.input);
  const term = input.value.trim();
  if (!manualId || !term || control.disabled) return;
  const currentSession = session;
  control.disabled = true;
  control.textContent = selected === "ask" ? "正在查找资料…" : "查询中…";
  $("manual").disabled = true;
  $("lookup-modes").disabled = true;
  input.readOnly = true;
  clearLookup();
  if (selected === "ask") notice($("lookup-notice"), "正在检索所选手册，请稍候。");
  try {
    const body = { manual_id: manualId, [mode.parameter]: term };
    if (selected === "ask") {
      lookupStream = new AbortController();
      $("lookup-stop").hidden = false;
      const response = await streamApi(
        "/ask/stream", body, lookupStream, streamPreview($("lookup-answer"), $("lookup-notice")),
      );
      notice($("lookup-notice"));
      renderAnswer(manualId, response);
      return;
    }
    const response = await api("/search", { method: "POST", body });
    if (response.matches.length === 0) {
      notice($("lookup-notice"), "所选手册未找到匹配记录。请核对设备型号、版本和查询词。");
      return;
    }
    notice($("lookup-notice"), `找到 ${response.matches.length} 条记录，请核对手册原文。`);
    $("results").replaceChildren(...response.matches.map((match) => renderMatch(manualId, match)));
    $("results").hidden = false;
  } catch (error) {
    if (selected === "ask" && currentSession === session) clearLookup();
    showError($("lookup-notice"), error);
  } finally {
    if (currentSession === session) {
      lookupStream = null;
      $("lookup-stop").hidden = true;
      control.textContent = mode.button;
      control.disabled = false;
      $("manual").disabled = false;
      $("lookup-modes").disabled = false;
      input.readOnly = false;
    }
  }
});

$("lookup-stop").addEventListener("click", () => lookupStream?.abort());

function syncRetrievalControls() {
  const select = $("retrieval-manual");
  const unavailable = manualsLoading || !select.value || retrievalBusy;
  select.disabled = unavailable;
  $("retrieval-query").readOnly = retrievalBusy;
  $("compare-button").disabled = unavailable;
  $("comparison-rerank").disabled = unavailable;
}

function syncAgentControls() {
  const busy = threadLoading || draftDecision || Boolean(agentStream);
  const unavailable = busy || !$("agent-device").value;
  $("agent-device").disabled = busy || devicesLoading || !devices.length;
  $("agent-thread").disabled = unavailable;
  $("new-thread").disabled = unavailable;
  $("agent-query").disabled = !$("agent-device").value;
  $("agent-query").readOnly = busy || Boolean(activeThread?.pending_draft);
  $("agent-button").disabled = unavailable || Boolean(activeThread?.pending_draft);
}

function clearRetrievalResult(id) {
  const container = $(id);
  container.replaceChildren();
  container.hidden = true;
}

function clearComparison() {
  clearRetrievalResult("comparison-results");
  notice($("retrieval-agent-notice"));
}

$("retrieval-manual").addEventListener("change", clearComparison);
$("retrieval-query").addEventListener("input", clearComparison);
$("comparison-rerank").addEventListener("change", clearComparison);
$("agent-device").addEventListener("change", () => {
  $("agent-thread").replaceChildren(new Option("新对话", ""));
  $("agent-query").value = "";
  notice($("agent-notice"));
  setThread(null);
  if ($("agent-device").value) void loadThreadList();
});

function threadOption(thread) {
  const version = thread.version ? ` · 版本 ${thread.version}` : "";
  return new Option(`对话 ${stamp(thread.created_at)}${version}`, thread.id);
}

function setThread(thread, liveResult = null) {
  activeThread = thread;
  liveRepair = liveResult?.repair ? { runId: liveResult.trace.run_id, value: liveResult.repair } : null;
  const list = $("agent-thread");
  if (thread) {
    const existing = [...list.options].find((option) => option.value === thread.id);
    if (existing) existing.replaceWith(threadOption(thread));
    else list.append(threadOption(thread));
  }
  list.value = thread?.id || "";
  renderThread();
  syncAgentControls();
}

async function loadThreadList(selectId) {
  const deviceId = $("agent-device").value;
  if (!deviceId || !account) return;
  const currentSession = session;
  const request = ++threadRequest;
  threadLoading = true;
  syncAgentControls();
  try {
    const threads = await api(`/agent/threads?device_id=${encodeURIComponent(deviceId)}`);
    const preferred = selectId ?? activeThread?.id ?? threads[0]?.id ?? "";
    const next = threads.some((thread) => thread.id === preferred) ? preferred : "";
    const current = next ? await api(`/agent/threads/${next}`) : null;
    if (request !== threadRequest || session !== currentSession || $("agent-device").value !== deviceId) return;
    $("agent-thread").replaceChildren(new Option("新对话", ""), ...threads.map(threadOption));
    setThread(current);
  } catch (error) {
    if (request === threadRequest && session === currentSession) showError($("agent-notice"), error);
  } finally {
    if (request === threadRequest && session === currentSession) {
      threadLoading = false;
      syncAgentControls();
    }
  }
}

$("agent-thread").addEventListener("change", () => {
  notice($("agent-notice"));
  const id = $("agent-thread").value;
  if (id) void loadThreadList(id);
  else setThread(null);
});
$("new-thread").addEventListener("click", () => {
  setThread(null);
  notice($("agent-notice"));
  $("agent-query").value = "";
  $("agent-query").focus();
});
$("agent-stop").addEventListener("click", () => agentStream?.abort());

function renderRetrievalCard(title, manualId, result, allowReport = false) {
  const card = element("section", "comparison-card");
  const heading = element("div", "strategy-state");
  heading.append(element("h3", "", title));
  if (result.effective_strategy !== result.strategy) {
    const effective = strategyLabels[result.effective_strategy] || result.effective_strategy;
    heading.append(element("span", "state", `实际 ${effective}`));
  }
  card.append(heading);
  if (result.fallback_reason) {
    const explanation = fallbackLabels[result.fallback_reason] || "服务使用了备用检索策略。";
    card.append(element("p", "strategy-fallback", explanation));
  }
  if (result.rerank?.status === "applied") {
    card.append(element("p", "order-meta", `已重排 · ${result.rerank.model} · ${result.rerank.latency_ms} ms`));
  } else if (result.rerank?.status === "fallback") {
    card.append(element("p", "strategy-fallback", "重排不可用，保留混合检索顺序。"));
  }
  if (result.matches.length) {
    const list = element("ul", "results");
    list.append(...result.matches.map((match) => renderMatch(manualId, match, null, allowReport)));
    card.append(list);
  } else {
    card.append(element("p", "order-meta", result.reason || "所选手册未找到匹配记录。"));
  }
  return card;
}

function renderAgentTrace(trace) {
  const panel = element("div", "agent-trace");
  const summary = element("div", "strategy-state");
  summary.append(
    element("h3", "", "执行记录"),
    element("span", "state", agentStatusLabels[trace.status] || trace.status),
    element("span", "order-meta", `${trace.elapsed_ms} ms`),
  );
  const metadata = element("p", "order-meta", `运行 ID ${trace.run_id} · 请求 ID ${trace.request_id}`);
  const strategy = strategyLabels[trace.effective_strategy] || trace.effective_strategy;
  const steps = element("ol", "agent-steps");
  for (const step of trace.steps) {
    const tool = agentToolLabels[step.tool] || step.tool;
    steps.append(element("li", "", `${tool} · ${step.elapsed_ms} ms`));
  }
  panel.append(summary, metadata, element("p", "order-meta", `实际检索 ${strategy}`), steps);
  if (trace.status === "step_limit") {
    panel.append(element("p", "order-meta", "已完成检索。允许 2 步后可继续生成回答或草稿。"));
  }
  if (trace.status === "needs_selection") {
    panel.append(element("p", "order-meta", "请从候选中确认一个报警码，或输入该报警码后重新运行。"));
  }
  return panel;
}

function openAgentOrder(orderId) {
  $("order-status-filter").value = "";
  void loadOrders(1, orderId);
  $("work-orders").scrollIntoView({ block: "start" });
}

function renderRepairCheck(repair, isLive) {
  const card = element("section", "answer-card repair-check");
  const header = element("div", "answer-meta");
  header.append(element("h3", "", "设备检查"));
  if (repair.device) {
    header.append(element("span", "state", labels[repair.device.status] || repair.device.status));
    card.append(header, element("p", "order-meta", `${repair.device.asset_code} · ${repair.device.name}`));
  } else {
    card.append(header);
  }
  const historicalOrder = !isLive && ["visible_order", "restricted_order"].includes(repair.availability);
  const message = historicalOrder ? "这轮查询时设备已有活动工单。可重新询问当前进度。" : repair.message;
  if (message) card.append(element("p", "answer-text", message));
  if (isLive && repair.availability === "visible_order" && repair.active_order?.id) {
    const order = repair.active_order;
    const status = labels[order.status] || order.status;
    card.append(button(`查看工单 #${order.id} · ${status}`, () => openAgentOrder(order.id)));
  }
  return card;
}

function renderThreadTurn(manualId, turn) {
  const container = element("article", "thread-turn");
  container.append(element("p", "thread-query", turn.user_query));
  const result = turn.result;
  const current = liveRepair?.runId === result.trace.run_id ? liveRepair.value : null;
  const repair = current || result.repair;
  if (repair) container.append(renderRepairCheck(repair, Boolean(current)));
  if (result.answer) {
    if (result.retrieval.fallback_reason) {
      const explanation = fallbackLabels[result.retrieval.fallback_reason] || "服务使用了备用检索策略。";
      container.append(element("p", "strategy-fallback", explanation));
    }
    const answer = element("section", "answer-card");
    answer.setAttribute("aria-label", "手册问答结果");
    renderAnswer(manualId, result.answer, answer, false);
    container.append(answer);
  } else if (result.draft) {
    container.append(element("p", "order-meta", `已生成报修草稿 · ${result.draft.title}`));
  } else if (!repair || result.retrieval.matches.length || (repair.availability === "clear" && repair.action === "report")) {
    container.append(renderRetrievalCard("手册检索结果", manualId, result.retrieval));
  }
  if (result.trace.status === "needs_selection") {
    const exampleCode = result.retrieval.matches[0]?.code;
    const example = exampleCode ? `如「${exampleCode}，启动后停机，请帮我报修」。` : "";
    container.append(element("p", "notice", `请核对设备显示的报警码，带上现场现象后再发送。${example}`));
  }
  const trace = element("details", "thread-trace");
  trace.append(element("summary", "", "执行记录"), renderAgentTrace(result.trace));
  if (result.answer && result.retrieval.rerank?.status === "applied") {
    trace.append(element("p", "order-meta", `重排耗时 ${result.retrieval.rerank.latency_ms} ms`));
  }
  container.append(trace);
  return container;
}

function renderThread() {
  const container = $("agent-results");
  container.replaceChildren();
  container.hidden = !activeThread?.turns.length && !activeThread?.pending_draft && !activeThread?.last_draft;
  if (container.hidden) return;
  container.append(...activeThread.turns.map((turn) => renderThreadTurn(activeThread.manual_id, turn)));
  const pending = activeThread.pending_draft;
  if (!pending) {
    const last = activeThread.last_draft;
    if (last?.status === "confirmed") container.append(element("p", "notice", "最近的报修草稿已确认并提交。"));
    return;
  }
  const card = element("section", "answer-card thread-confirm");
  card.append(
    element("h3", "", "确认报修草稿"),
    element("p", "thread-query", pending.draft.title),
    element("p", "answer-text", pending.draft.description),
  );
  if (pending.draft.source) card.append(sourceLine(pending.draft.source));
  const device = devices.find((item) => item.id === activeThread.device_id);
  if (device) card.append(element("p", "order-meta", `报修设备 ${device.asset_code} · ${device.name} · ${device.location}`));
  const confirm = button("确认并提交工单", () => void resolveThreadDraft(true));
  confirm.className = "button primary";
  confirm.disabled = draftDecision || !device;
  const discard = button("放弃草稿", () => void resolveThreadDraft(false));
  discard.disabled = draftDecision;
  const actions = element("div", "thread-decision");
  if (account?.role !== "technician") actions.append(confirm);
  actions.append(discard);
  card.append(actions);
  container.append(card);
}

async function resolveThreadDraft(confirm) {
  const thread = activeThread;
  if (draftDecision || agentStream || !thread?.pending_draft || (confirm && !thread.device_id)) return;
  const currentSession = session;
  const base = `/agent/threads/${thread.id}`;
  const body = { draft_id: thread.pending_draft.id, expected_version: thread.version };
  const target = $("agent-notice");
  draftDecision = true;
  syncAgentControls();
  renderThread();
  notice(target, confirm ? "正在确认草稿…" : "正在放弃草稿…");
  try {
    if (confirm) {
      const deviceId = thread.device_id;
      const retrySlot = `repair-confirm:${account.id}:${thread.id}:${body.draft_id}:${body.expected_version}:${deviceId}`;
      const result = await command(`${base}/confirm`, { ...body, device_id: deviceId }, "POST", retrySlot);
      await loadThreadList(thread.id);
      if (session !== currentSession) return;
      notice(target, "已提交报修工单。 ");
      target.append(button(`查看工单 #${result.work_order.id}`, () => openAgentOrder(result.work_order.id)));
      void loadOrders(1, result.work_order.id, "已提交报修工单。");
      void loadReportDevices();
    } else {
      setThread(await api(`${base}/reject`, { method: "POST", body }));
      notice(target, "已放弃草稿，可以继续对话。");
    }
  } catch (error) {
    if (session === currentSession) {
      if (error.status === 409) await loadThreadList(thread.id);
      if (session !== currentSession) return;
      if (error.code === "active_work_order_exists") {
        notice(target, "此设备已有活动工单。放弃草稿后，可以询问当前报修进度。", "error");
      } else {
        showError(target, error);
      }
    }
  } finally {
    if (session === currentSession) {
      draftDecision = false;
      syncAgentControls();
      renderThread();
    }
  }
}

$("agent-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const deviceId = $("agent-device").value;
  const input = $("agent-query");
  const query = input.value.trim();
  const target = $("agent-notice");
  if (!deviceId || agentStream || threadLoading || draftDecision || activeThread?.pending_draft) return;
  if (!query) {
    notice(target, "请输入故障现象、手册问题或报修进度。", "error");
    return;
  }
  const currentSession = session;
  const controller = new AbortController();
  agentStream = controller;
  syncAgentControls();
  $("agent-button").textContent = "处理中…";
  $("agent-stop").hidden = false;
  clearRetrievalResult("agent-preview");
  notice(target, "正在检查设备和工单状态…");
  try {
    let thread = activeThread;
    if (!thread) {
      thread = await api("/agent/threads", { method: "POST", body: { device_id: deviceId } });
      setThread(thread);
    }
    const result = await streamApi(
      `/agent/threads/${thread.id}/turns/stream`,
      { query, intent: "auto", expected_version: thread.version },
      controller, streamPreview($("agent-preview"), target),
    );
    if (currentSession !== session || $("agent-device").value !== deviceId) return;
    setThread(result.thread, result);
    input.value = "";
    notice(target);
  } catch (error) {
    if (currentSession === session && $("agent-device").value === deviceId) {
      if (activeThread) await loadThreadList(activeThread.id);
      if (currentSession === session) showError(target, error);
    }
  } finally {
    if (currentSession === session) {
      agentStream = null;
      $("agent-stop").hidden = true;
      $("agent-button").textContent = "发送";
      clearRetrievalResult("agent-preview");
      syncAgentControls();
    }
  }
});

$("retrieval-agent-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const manualId = $("retrieval-manual").value;
  const query = $("retrieval-query").value.trim();
  const target = $("retrieval-agent-notice");
  if (retrievalBusy || manualsLoading || !manualId) return;
  if (!query) {
    notice(target, "请输入报警码、故障描述或问题。", "error");
    return;
  }
  const control = $("compare-button");
  const rerank = $("comparison-rerank").value;
  const currentSession = session;
  retrievalBusy = true;
  syncRetrievalControls();
  control.textContent = "检索对比中…";
  clearRetrievalResult("comparison-results");
  notice(target, "正在比较词法、向量和混合检索。首次向量查询可能需要建立索引。");
  try {
    const results = await Promise.allSettled(retrievalStrategies.map((strategy) => api("/retrieve", {
      method: "POST",
      body: {
        manual_id: manualId, query, strategy, top_k: 3,
        ...(strategy === "hybrid" && rerank ? { rerank: rerank === "on" } : {}),
      },
    })));
    if (currentSession !== session || $("retrieval-manual").value !== manualId) return;
    const cards = results.map((result, index) => {
      const title = `${strategyLabels[retrievalStrategies[index]]}检索`;
      if (result.status === "fulfilled") return renderRetrievalCard(title, manualId, result.value);
      const card = element("section", "comparison-card");
      card.append(element("h3", "", title), element("p", "strategy-fallback", result.reason.message));
      return card;
    });
    const compare = $("comparison-results");
    compare.replaceChildren(...cards);
    compare.hidden = false;
    const failed = results.some((result) => result.status === "rejected");
    notice(target, failed ? "有检索请求未完成，请查看各策略的结果。" : "三种检索已完成。", failed ? "error" : "info");
  } catch (error) {
    if (currentSession === session && $("retrieval-manual").value === manualId) showError(target, error);
  } finally {
    if (currentSession === session) {
      retrievalBusy = false;
      control.textContent = "对比三种检索";
      syncRetrievalControls();
    }
  }
});

function fillAgentDevices() {
  const select = $("agent-device");
  const previous = select.value;
  select.replaceChildren(new Option(devices.length ? "选择设备" : "设备台账暂无记录", ""));
  for (const device of devices) {
    select.append(new Option(`${device.asset_code} · ${device.name} · ${device.location} · ${labels[device.status]}`, device.id));
  }
  if (devices.some((device) => device.id === previous)) {
    select.value = previous;
  } else if (previous) {
    threadRequest += 1;
    threadLoading = false;
    $("agent-thread").replaceChildren(new Option("新对话", ""));
    $("agent-query").value = "";
    setThread(null);
    notice($("agent-notice"), "原设备已无法选择，请重新选择设备。");
  }
}

function fillReportDevices() {
  const select = $("order-device");
  const previous = select.value;
  const relevant = devices.filter((device) => (
    ["operational", "out_of_service"].includes(device.status)
    && (!selection || device.model === selection.match.source.model)
  ));
  select.replaceChildren(new Option(relevant.length ? "选择设备" : "暂无可报修的匹配设备", ""));
  for (const device of relevant) {
    select.append(new Option(`${device.asset_code} · ${device.name} · ${device.location}`, device.id));
  }
  if (relevant.some((device) => device.id === previous)) select.value = previous;
}

async function loadReportDevices() {
  const currentSession = session;
  const request = ++deviceRequest;
  const target = $("agent-notice");
  devicesLoading = true;
  syncAgentControls();
  try {
    const entries = await fetchPages("/devices");
    if (currentSession !== session || request !== deviceRequest) return;
    devices = entries;
    fillAgentDevices();
    fillReportDevices();
  } catch (error) {
    if (currentSession === session && request === deviceRequest) {
      showError(target, error);
      target.append(button("重新加载设备", () => {
        notice(target);
        void loadReportDevices();
      }));
      if (account?.role !== "technician") showError($("draft-notice"), error);
    }
  } finally {
    if (currentSession === session && request === deviceRequest) {
      devicesLoading = false;
      syncAgentControls();
    }
  }
}

function openReport(nextSelection = null, preparedDraft = null) {
  if (draftBusy) return;
  resetReport();
  selection = nextSelection;
  $("draft-workspace").hidden = false;
  $("draft-empty").hidden = true;
  $("selected-alarm").hidden = !selection;
  $("draft-button").hidden = !selection;
  $("draft-button").textContent = "生成工单草稿";
  $("work-order-form").hidden = Boolean(selection);
  if (selection) {
    const { match } = selection;
    $("selected-alarm").replaceChildren(
      element("strong", "", `${match.source.model} · ${match.code}`), sourceLine(match.source),
    );
  }
  fillReportDevices();
  void loadReportDevices();
  if (preparedDraft) applyReportDraft(preparedDraft);
  updateDraftControls();
  $(preparedDraft ? "order-device" : "observation").focus();
}

$("direct-report").addEventListener("click", () => openReport());
function updateDraftControls() {
  for (const id of ["direct-report", "draft-button", "order-device"]) $(id).disabled = draftBusy;
  for (const id of ["observation", "order-title", "order-description"]) $(id).readOnly = draftBusy;
  $("submit-order").disabled = draftBusy || Boolean(selection && !activeDraft);
}

function applyReportDraft(draft) {
  activeDraft = draft;
  $("observation").value = draft.observation;
  $("order-title").value = draft.title;
  $("order-description").value = draft.description;
  $("draft-state").hidden = false;
  $("work-order-form").hidden = false;
  $("draft-button").textContent = "重新生成草稿";
  notice($("draft-notice"), "核对设备、标题和说明后提交工单。");
}

$("draft-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!selection || draftBusy) return;
  const observation = $("observation").value.trim();
  if (!observation) return;
  const currentSession = session;
  draftBusy = true;
  updateDraftControls();
  try {
    const body = { manual_id: selection.manualId, alarm_code: selection.match.code, observation };
    const draft = await api("/drafts", { method: "POST", body });
    applyReportDraft(draft);
    $("order-device").focus();
  } catch (error) {
    showError($("draft-notice"), error);
  } finally {
    if (currentSession === session) {
      draftBusy = false;
      updateDraftControls();
    }
  }
});

$("work-order-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (draftBusy || (selection && !activeDraft) || !$("draft-form").reportValidity()) return;
  const body = { ...dataFrom(event.currentTarget), observation: $("observation").value.trim() };
  if (selection) Object.assign(body, { manual_id: selection.manualId, alarm_code: selection.match.code });
  const currentSession = session;
  draftBusy = true;
  updateDraftControls();
  $("submit-order").textContent = "提交中…";
  try {
    const order = await command("/work-orders", body);
    resetReport();
    notice($("draft-notice"), `工单 #${order.id} 已提交。`);
    $("order-status-filter").value = "";
    orderPage = 1;
    void loadOrders(1, order.id);
    void loadReportDevices();
  } catch (error) {
    showError($("draft-notice"), error);
  } finally {
    if (currentSession === session) {
      draftBusy = false;
      $("submit-order").textContent = "确认并保存工单";
      updateDraftControls();
    }
  }
});

async function loadTechnicians() {
  technicians = await fetchPages("/users/technicians");
}

function actionOptions(select, actions) {
  select.replaceChildren(...actions.map((action) => new Option(labels[action], action)));
}

function renderOrderActions(order) {
  const actions = orderActions[account.role][order.status] || [];
  if (!actions.length) return null;
  const form = element("form", "fields editor action-form");
  const select = element("select");
  const assignee = element("select");
  const assigneeField = field("维修员", assignee);
  const noteInput = element("textarea");
  noteInput.rows = 2;
  noteInput.maxLength = 1000;
  const noteField = field("动作备注", noteInput);
  const submit = element("button", "button primary compact", "执行工单动作");
  submit.type = "submit";
  const status = element("p", "notice");
  status.hidden = true;
  status.setAttribute("role", "status");
  actionOptions(select, actions);
  function syncAction() {
    const action = select.value;
    const needsAssignee = ["assign", "reassign"].includes(action);
    assigneeField.hidden = !needsAssignee;
    assignee.required = needsAssignee;
    assignee.disabled = !needsAssignee;
    assignee.replaceChildren(new Option("选择维修员", ""));
    for (const technician of technicians) {
      if (action !== "reassign" || technician.id !== order.assignee_id) {
        assignee.append(new Option(technician.display_name, technician.id));
      }
    }
    noteInput.required = ["reassign", "resolve", "reject_resolution", "close", "cancel"].includes(action);
  }
  select.addEventListener("change", syncAction);
  syncAction();
  form.append(field("工单动作", select), assigneeField, noteField, submit, status);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = { action: select.value, expected_version: order.version };
    if (!assignee.disabled) body.assignee_id = assignee.value;
    if (noteInput.value.trim()) body.note = noteInput.value.trim();
    submit.disabled = true;
    notice(status);
    try {
      await command(`/work-orders/${order.id}/transitions`, body);
      await loadOrders(orderPage, order.id, "工单已更新。");
      if (account && account.role !== "technician") void loadReportDevices();
    } catch (error) {
      showError(status, error);
    } finally {
      submit.disabled = false;
    }
  });
  return form;
}

async function loadLogs(orderId, container, page = 1) {
  try {
    const result = await api(`/work-orders/${orderId}/logs?page=${page}&page_size=20`);
    const list = element("ol", "log-list");
    for (const log of result.items) {
      const line = [
        labels[log.action], labels[log.to_status], `#${log.actor_id}`, stamp(log.created_at),
      ].join(" · ");
      const item = element("li", "", line);
      if (log.note) item.append(element("p", "log-note", log.note));
      list.append(item);
    }
    const controls = element("div", "pagination");
    paging(controls, result, (nextPage) => loadLogs(orderId, container, nextPage));
    container.replaceChildren(element("h3", "", "处理记录"), list, controls);
  } catch (error) {
    if (error.code !== "session_changed") {
      container.replaceChildren(element("p", "notice", error.message));
      container.firstChild.dataset.tone = "error";
    }
  }
}

function renderOrder(order, openId) {
  const item = element("li");
  const details = element("details");
  const summary = element("summary");
  summary.append(
    element("strong", "", order.title),
    element("span", "order-meta", `#${order.id} · ${labels[order.status]} · ${stamp(order.created_at)}`),
  );
  const content = element("div", "order-body");
  details.append(summary, content);
  let loading = false;
  details.addEventListener("toggle", async () => {
    if (!details.open || loading || content.dataset.loaded) return;
    loading = true;
    content.replaceChildren(element("p", "order-meta", "正在加载…"));
    try {
      const current = await api(`/work-orders/${order.id}`);
      const meta = `设备 #${current.device_id} · ${labels[current.status]} · 版本 ${current.version}`;
      content.replaceChildren(
        element("p", "order-meta", meta),
        element("h3", "", "现场现象"),
        element("p", "", current.observation),
        element("h3", "", "工单说明"),
        element("p", "", current.description),
      );
      if (current.source) content.append(sourceLine(current.source));
      const logs = element("div", "order-logs editor");
      content.append(logs);
      void loadLogs(order.id, logs);
      if (account.role === "supervisor" && ["submitted", "assigned", "in_progress"].includes(current.status)) {
        await loadTechnicians();
      }
      const actions = renderOrderActions(current);
      if (actions) content.append(actions);
      content.dataset.loaded = "true";
    } catch (error) {
      if (error.code !== "session_changed") {
        content.replaceChildren(element("p", "notice", error.message));
        content.firstChild.dataset.tone = "error";
      }
    } finally {
      loading = false;
    }
  });
  item.append(details);
  details.open = order.id === openId;
  return item;
}

async function loadOrders(page = orderPage, openId, message = "") {
  const id = ++ordersRequest;
  const refresh = $("refresh-orders");
  const selected = $("selected-order");
  selected.replaceChildren();
  selected.hidden = true;
  refresh.disabled = true;
  const filters = new URLSearchParams({ page });
  const requestedStatus = $("order-status-filter").value;
  if (requestedStatus) filters.set("status", requestedStatus);
  try {
    const result = await api(`/work-orders?${filters}`);
    if (id !== ordersRequest) return;
    orderPage = result.page;
    $("order-list").replaceChildren(...result.items.map((order) => renderOrder(order, openId)));
    $("order-list").hidden = !result.items.length;
    $("orders-empty").hidden = Boolean(result.items.length);
    paging($("orders-pagination"), result, loadOrders);
    notice($("orders-notice"), message);
    if (openId && !result.items.some((order) => order.id === openId)) {
      const order = await api(`/work-orders/${openId}`);
      if (id !== ordersRequest) return;
      selected.replaceChildren(renderOrder(order, openId));
      selected.hidden = false;
      $("orders-empty").hidden = true;
    }
  } catch (error) {
    if (id === ordersRequest) showError($("orders-notice"), error);
  } finally {
    if (id === ordersRequest) refresh.disabled = false;
  }
}

for (const status of orderStatuses) $("order-status-filter").append(new Option(labels[status], status));
$("refresh-orders").addEventListener("click", () => void loadOrders());
$("order-filters").addEventListener("submit", (event) => {
  event.preventDefault();
  void loadOrders(1);
});

function deviceActions(device) {
  if (device.status === "operational") return ["take_out_of_service", "retire"];
  if (device.status === "out_of_service") return ["restore", "retire"];
  return [];
}

function makeDeviceEditor(device) {
  const form = element("form", "fields editor action-form");
  const name = element("input");
  name.name = "name";
  name.value = device.name;
  name.maxLength = 120;
  name.required = true;
  const location = element("input");
  location.name = "location";
  location.value = device.location;
  location.maxLength = 120;
  location.required = true;
  const submit = element("button", "button secondary compact", "保存台账修改");
  submit.type = "submit";
  form.append(field("设备名称", name), field("位置", location), submit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    try {
      const body = { ...dataFrom(form), expected_version: device.version };
      await command(`/devices/${device.id}`, body, "PATCH");
      await loadInventory(inventoryPage, "台账已更新。");
      void loadReportDevices();
    } catch (error) {
      showError($("inventory-notice"), error);
    } finally {
      submit.disabled = false;
    }
  });
  return form;
}

function renderDevice(device) {
  const item = element("li");
  const detail = element("details");
  const summary = element("summary", "", `${device.asset_code} · ${device.name}`);
  summary.append(element("span", "state", labels[device.status]));
  detail.append(
    summary,
    element("p", "order-meta", `${device.model} · ${device.location} · 版本 ${device.version}`),
  );
  if (device.status !== "retired") detail.append(makeDeviceEditor(device));

  const actions = deviceActions(device);
  if (actions.length) {
    const form = element("form", "fields editor action-form");
    const select = element("select");
    actionOptions(select, actions);
    const submit = element("button", "button secondary compact", "更新设备状态");
    submit.type = "submit";
    form.append(field("状态动作", select), submit);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      submit.disabled = true;
      try {
        await command(`/devices/${device.id}/transitions`, {
          action: select.value,
          expected_version: device.version,
        });
        await loadInventory(inventoryPage, "设备状态已更新。");
        void loadReportDevices();
      } catch (error) {
        showError($("inventory-notice"), error);
      } finally {
        submit.disabled = false;
      }
    });
    detail.append(form);
  }
  item.append(detail);
  return item;
}

async function loadInventory(page = inventoryPage, message = "") {
  try {
    const result = await api(`/devices?page=${page}`);
    inventoryPage = result.page;
    $("inventory-list").replaceChildren(...result.items.map(renderDevice));
    notice($("inventory-notice"), message || (result.total ? "" : "台账中暂无设备。"));
    paging($("inventory-pagination"), result, loadInventory);
  } catch (error) {
    showError($("inventory-notice"), error);
  }
}

$("device-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("button");
  submit.disabled = true;
  try {
    await command("/devices", dataFrom(form));
    form.reset();
    await loadInventory(1, "设备已登记。");
    void loadReportDevices();
  } catch (error) {
    showError($("inventory-notice"), error);
  } finally {
    submit.disabled = false;
  }
});

function renderManual(manual, expanded = false) {
  const item = element("li");
  const detail = element("details");
  detail.open = expanded;
  const summary = element("summary", "", `${manual.model} · ${manual.title}`);
  summary.append(element("span", "state", labels[manual.status]));
  detail.append(summary, sourceLine(manual), element("p", "order-meta", manual.id));
  if (manual.status === "archived") {
    item.append(detail);
    return item;
  }
  const actions = manual.status === "draft" ? ["publish", "archive"] : ["archive"];
  const form = element("form", "fields editor action-form");
  const select = element("select");
  actionOptions(select, actions);
  const submit = element("button", "button secondary compact", "更新手册状态");
  submit.type = "submit";
  form.append(field("状态动作", select), submit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    const currentSession = session;
    try {
      const updated = await command(`/manuals/${manual.id}/transitions`, {
        action: select.value,
        expected_status: manual.status,
      });
      if ($("pdf-import-preview").dataset.manualId === updated.id) {
        renderImportPreview(updated);
        const message = updated.status === "published" ? "手册已发布，可在手册查询中选择该版本。" : "手册已归档。";
        notice($("pdf-import-notice"), message);
      }
      await loadCatalog(catalogPage, "手册状态已更新。");
      if (currentSession === session) {
        clearLookup();
        void loadManuals();
      }
    } catch (error) {
      showError($("catalog-notice"), error);
    } finally {
      submit.disabled = false;
    }
  });
  detail.append(form);
  item.append(detail);
  return item;
}

async function loadCatalog(page = catalogPage, message = "") {
  try {
    const result = await api(`/manuals?page=${page}`);
    catalogPage = result.page;
    $("catalog-list").replaceChildren(...result.items.map((manual) => renderManual(manual)));
    notice($("catalog-notice"), message || (result.total ? "" : "目录中暂无手册。"));
    paging($("catalog-pagination"), result, loadCatalog);
  } catch (error) {
    showError($("catalog-notice"), error);
  }
}

$("manual-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("button");
  const data = dataFrom(form);
  let alarms;
  try {
    alarms = JSON.parse(data.alarms);
    if (!Array.isArray(alarms)) throw new Error();
  } catch {
    notice($("catalog-notice"), "报警索引须为有效的 JSON 数组。", "error");
    return;
  }
  submit.disabled = true;
  try {
    await command("/manuals", { ...data, alarms });
    form.reset();
    await loadCatalog(1, "手册草稿已保存。");
  } catch (error) {
    showError($("catalog-notice"), error);
  } finally {
    submit.disabled = false;
  }
});

function renderImportPreview(manual) {
  const preview = $("pdf-import-preview");
  preview.dataset.manualId = manual?.id || "";
  preview.replaceChildren(...(manual ? [renderManual(manual, true)] : []));
  preview.hidden = !manual;
}

$("pdf-import-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const control = $("pdf-import-button");
  if (control.disabled || account?.role !== "supervisor") return;
  const target = $("pdf-import-notice");
  const data = new FormData(form);
  const file = $("pdf-import-file").files[0];
  const start = Number(data.get("start_page"));
  const end = Number(data.get("end_page"));
  if (!file?.size || file.size > maxPdfBytes) {
    notice(target, "请选择大小不超过 25 MiB 的 PDF 文件。", "error");
    return;
  }
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1
      || end < start || end - start + 1 > maxImportPages) {
    notice(target, "起始页和结束页须为正整数，单次最多导入 40 页。", "error");
    return;
  }
  data.set("start_page", String(start));
  data.set("end_page", String(end));
  const original = data.get("original_url").trim();
  if (original) {
    try {
      const url = new URL(original);
      if (url.protocol !== "https:" || url.username || url.password) throw new Error();
      data.set("original_url", original);
    } catch {
      notice(target, "请输入没有账号凭据的厂商 HTTPS 链接。", "error");
      return;
    }
  } else {
    data.delete("original_url");
  }
  const currentSession = session;
  control.disabled = true;
  control.textContent = "正在导入…";
  notice(target, "正在提取所选页面的报警记录。");
  try {
    const signature = await file.slice(0, 5).text();
    if (session !== currentSession) throw changedSession();
    if (signature !== "%PDF-") throw new Error("请选择有效的 PDF 文件。");
    const metadata = JSON.stringify([...data].filter(([name]) => name !== "file"));
    if (pendingImport?.file !== file || pendingImport.metadata !== metadata) {
      pendingImport = { file, metadata, key: requestKey() };
    }
    const result = await api("/manuals/import", { method: "POST", body: data, key: pendingImport.key });
    pendingImport = null;
    form.reset();
    renderImportPreview(result.manual);
    notice(target, `已从 PDF 第 ${result.start_page}–${result.end_page} 页提取 ${result.entries} 条报警记录。核对后可发布手册。SHA-256 ${result.sha256}`);
    void loadCatalog(1);
  } catch (error) {
    showError(target, error);
  } finally {
    if (currentSession === session) {
      control.disabled = false;
      control.textContent = "导入为手册草稿";
    }
  }
});

$("refresh-inventory").addEventListener("click", () => void loadInventory());
$("refresh-catalog").addEventListener("click", () => {
  void loadCatalog();
  void loadManuals();
});
