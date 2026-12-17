"use strict";
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const S = { token: localStorage.getItem("jv_token") || "", state: null, es: null, online: false, chatStream: {}, draft: {}, att: {} };
// 큰 사진은 가로세로 2000px 이하로 줄여 올린다(전송 시간·사용량 절약). 작은 스크린샷은 그대로.
function shrink(file) {
  return new Promise((ok, bad) => { const rd = new FileReader(); rd.onerror = () => bad(new Error("파일을 읽지 못했어요"));
    rd.onload = () => { const url = rd.result; if (file.size < 1.5e6 || file.type === "image/gif") return ok(url);
      const im = new Image(); im.onerror = () => ok(url); im.onload = () => { const k = Math.min(1, 2000 / Math.max(im.width, im.height));
        const cv = document.createElement("canvas"); cv.width = Math.round(im.width * k); cv.height = Math.round(im.height * k);
        cv.getContext("2d").drawImage(im, 0, 0, cv.width, cv.height); ok(cv.toDataURL("image/jpeg", 0.88)); }; im.src = url; };
    rd.readAsDataURL(file); });
}
const FINE = matchMedia("(pointer: fine)").matches;  // PC(마우스): Enter 전송 / 휴대폰: 전송 버튼
const STATUS = {
  queued: ["대기", "run"], planning: ["계획 수립 중", "run"], plan_review: ["계획 승인 대기", "warn"], executing: ["구현 중", "run"],
  verifying: ["검증 중", "run"], review: ["diff 검토 대기", "warn"], merged: ["병합됨", "ok"], discarded: ["폐기", ""],
  failed: ["실패", "bad"], cancelled: ["취소", ""]
};
const ACTIVE = ["queued", "planning", "executing", "verifying"];

async function api(path, method = "GET", body) {
  const r = await fetch("/api" + path, {
    method, headers: { "Authorization": "Bearer " + S.token, ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined
  });
  if (r.status === 401) { S.token = ""; localStorage.removeItem("jv_token"); route(); throw new Error("인증이 필요합니다"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || r.statusText);
  return j;
}
function toast(m) { const t = $("#toast"); t.textContent = m; t.classList.add("show"); clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove("show"), 2800); }
const act = async (fn, ok) => { try { const r = await fn(); if (ok) toast(ok); return r; } catch (e) { toast("⚠ " + e.message); } };
const fmt = ts => new Date(ts * 1000).toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });

// ---------- 간단 마크다운(안전: 먼저 escape)
function md(src) {
  const blocks = []; let s = esc(src).replace(/```(\w*)\n?([\s\S]*?)```/g, (_, l, c) => { blocks.push(`<pre><code>${c}</code></pre>`); return `\u0000${blocks.length - 1}\u0000`; });
  s = s.replace(/`([^`\n]+)`/g, "<code>$1</code>").replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
  s = s.replace(/\n*\[첨부 이미지: [^\]\n]*?([0-9a-f]{16}\.(?:png|jpg|gif|webp|bmp))\]/g, (_, f) =>
    `<a href="/api/uploads/${f}?token=${encodeURIComponent(S.token)}" target="_blank"><img class="att" src="/api/uploads/${f}?token=${encodeURIComponent(S.token)}" loading="lazy"></a>`);
  s = s.replace(/\n[ \t]*-{3,}[ \t]*(?=\n|$)\n?/g, '<hr class="sep">');   // 대화 모드: 이 선 아래는 화면 전용(읽지 않음)
  s = s.replace(/작업 #(\d+)/g, '<a href="#/t/$1" style="color:var(--acc)">작업 #$1</a>');
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => blocks[i]);
}
const chip = st => { const [t, c] = STATUS[st] || [st, ""]; return `<span class="chip ${c}">${t}</span>`; };

// ---------- 라우팅
window.addEventListener("hashchange", route);
async function route() {
  const app = $("#app");
  if (!S.token) return loginView(app);
  if (!S.state) { try { S.state = await api("/state"); connect(); } catch (e) { return loginView(app, e.message); } }
  const p = location.hash.slice(1).split("/").filter(Boolean);
  if (p[0] === "p" && p[1]) return projectView(app, +p[1], p[2] === "memory" ? "memory" : "tasks");
  if (p[0] === "t" && p[1]) return taskView(app, +p[1]);
  return homeView(app, p[0] === "c" && p[1] ? +p[1] : null);
}

function loginView(app, err = "") {
  app.innerHTML = `<header><h1>Jarvis</h1></header><main><div class="card"><h3>접속</h3>
  <p class="mut">PC 터미널에 표시된 접속 토큰을 입력하세요.${err ? `<br><span style="color:var(--bad)">${esc(err)}</span>` : ""}</p>
  <input id="tk" type="password" placeholder="접속 토큰" autocomplete="current-password"><br><br><button class="pri" id="go">연결</button></div></main>`;
  $("#go").onclick = () => { S.token = $("#tk").value.trim(); localStorage.setItem("jv_token", S.token); S.state = null; route(); };
}

// ---------- 실시간(SSE) — 끊기면 자동 재연결 + 재동기화
function connect() {
  if (S.es) S.es.close();
  const es = S.es = new EventSource("/api/events?token=" + encodeURIComponent(S.token));
  es.onopen = () => { S.online = true; $("#dot")?.classList.add("on"); if (S.wasDown) { S.wasDown = false; route(); } };
  es.onerror = () => { S.online = false; S.wasDown = true; $("#dot")?.classList.remove("on"); };
  es.onmessage = m => { try { onEvent(JSON.parse(m.data)); } catch (_) { } };
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) { if (!S.online) connect(); else route(); } });

function onEvent(ev) {
  if (ev.type === "chat.delta") {
    const el = document.querySelector(`[data-mid="${ev.msg_id}"]`);
    if (el) { S.chatStream[ev.msg_id] = (S.chatStream[ev.msg_id] || el.dataset.raw || "") + ev.text; el.dataset.raw = S.chatStream[ev.msg_id]; el.innerHTML = md(S.chatStream[ev.msg_id]); scrollMsgs();
      if (S.cur && S.cur.cid === ev.conv_id) Speaker.feed(ev.msg_id, S.chatStream[ev.msg_id], false); }
  } else if (ev.type === "chat.done" || ev.type === "chat.error") {
    if (ev.error) toast("⚠ " + ev.error);
    if (ev.type === "chat.done" && S.cur && S.cur.cid === ev.conv_id) { S.replyAt = Date.now();
      Speaker.feed(ev.msg_id, S.chatStream[ev.msg_id] || document.querySelector(`[data-mid="${ev.msg_id}"]`)?.dataset.raw || ev.text || "", true); }
    if (document.querySelector(`[data-mid="${ev.msg_id}"]`) || (S.cur && S.cur.cid === ev.conv_id && $("#side"))) route();
    if (ev.type === "chat.done") notify("Jarvis", "답변이 도착했습니다");
  } else if (ev.type === "conv.project") {
    if (S.cur && S.cur.cid === ev.conv_id) { Object.assign(S.cur.conv, { project_id: ev.project_id, locked: ev.locked ? 1 : 0, guess_reason: ev.reason }); renderSide(); }
  } else if (ev.type === "chat.status") { if (S.cur && S.cur.cid === ev.conv_id) toast(ev.text);
  } else if (ev.type === "approval.request") { showApproval(ev);
  } else if (ev.type === "approval.done") { document.getElementById("ap_" + ev.id)?.remove();
  } else if (ev.type === "task.deleted") { if (location.hash.startsWith(`#/p/${ev.project_id}/tasks`)) route();
  } else if (ev.type === "task.update") {
    const t = ev.task;
    if (location.hash.startsWith(`#/t/${t.id}`) || location.hash.startsWith(`#/p/${t.project_id}/tasks`) || location.hash === "" || location.hash === "#/") route();
    if (["plan_review", "review", "failed", "merged"].includes(t.status)) notify("Jarvis · " + t.title, STATUS[t.status][0]);
  } else if (ev.type === "task.log") {
    const lg = $("#log"); if (lg && lg.dataset.tid == ev.task_id) { lg.insertAdjacentHTML("beforeend", logLine(ev)); lg.scrollTop = lg.scrollHeight; }
  }
}
// 말을 끊어 말해도 조각을 모았다가 '잠깐 조용해지면' 한 문장으로 합쳐서 처리한다.
// 호출어/명령 필터/전부처리 모드는 합친 문장에 적용. "취소"는 모은 말 버리기, "...끝/전송"은 즉시 처리.
const HOLD = { "1.5": 1500, "2.5": 2500, "4": 4000, "6": 6000 };
function startWake(SR) {
  if (S.rec) return; const buf = []; let timer = null;
  const rec = S.rec = new SR(); rec.lang = "ko-KR"; rec.continuous = true; rec.interimResults = true; rec.maxAlternatives = 3;
  const holdMs = () => HOLD[localStorage.getItem("jv_hold") || "2.5"] || 2500;
  const clean = t => t.replace(/\s+/g, " ").replace(/(\S+)(\s+\1)+/g, "$1").trim();  // 더듬은 반복 제거
  const flush = () => {
    clearTimeout(timer); timer = null; let text = clean(buf.join(" ")); buf.length = 0;
    if (!text) return;
    text = text.replace(/\s*(전송|보내줘|끝)\s*$/, "").trim();
    if (!text) return;
    handle(fixSpeech(text, lastAssistant()));   // 번호 답("일번"→"일본" 오인식)·물음표 보정
  };
  const handle = text => {
    const ap = document.querySelector('.modal[id^="ap_"]');   // 승인 창이 떠 있으면 말로 허용/거부 (정확히 그 말일 때만)
    if (ap) { const w = text.replace(/^(자비스|쟈비스|제이비스|jarvis)/i, "").replace(/[.!?,\s]/g, "");
      if (/^(허용|허용해|허용해줘|허용할게|승인|승인해|승인해줘)$/.test(w)) { ap.querySelector("#al").click(); cap("✅ 허용했어요"); }
      else if (/^(거부|거부해|거부해줘|하지마|안돼|안돼요)$/.test(w)) { ap.querySelector("#dn").click(); cap("🚫 거부했어요"); }
      else cap("🛡 승인 대기 중 — “허용” 또는 “거부”라고 말해 주세요 (들은 말: " + text + ")");
      return; }
    const wake = text.match(/(자비스|쟈비스|제이비스|jarvis)[\s,.!?]*(.*)$/i);
    const stripped = text.replace(/^(자비스|쟈비스|제이비스|jarvis)[\s,.!?]*/i, "").trim();
    const send = c => { if (S.lastCmd === c && Date.now() - S.lastAt < 4000) return; S.lastCmd = c; S.lastAt = Date.now(); cap("📨 전송: " + c); toast("🎤 " + c); window._jvSend?.(c, { voice: true }); };
    // Jarvis가 방금 묻거나 선택지를 줬으면 "네", "1번" 같은 짧은 답도 받는다. 그 외의 짧은 소리는 잡음으로 본다.
    const expecting = expectsAnswer(lastAssistant()) && Date.now() - Math.max(S.replyAt || 0, S.speakEnd || 0) < 60000;
    const filler = /^(어|음|아|으|그|저|오|와|흠)[.!?\s]*$/.test(stripped), yn = /^(네|응|예|아니|아니요|그래|맞아|좋아|싫어|\d+번?)[.!?\s]*$/.test(stripped);
    if (S.wakeMode === "all") { !filler && (expecting ? (yn || stripped.length >= 2) : (!yn && stripped.length >= 3)) ? send(stripped) : cap("🙈 너무 짧아 무시: " + text); }
    else if (wake && wake[2].trim()) { S.armedUntil = 0; send(wake[2].trim()); }
    else if (wake) { S.armedUntil = Date.now() + 10000; cap("🎧 네, 말씀하세요"); }
    else if (Date.now() < (S.armedUntil || 0)) { S.armedUntil = 0; send(text); }
    else cap("🙈 호출어 없음: " + text);
  };
  const arm = () => { clearTimeout(timer); timer = setTimeout(flush, holdMs()); };
  rec.onstart = () => cap("🟢 듣는 중… 말씀하세요");
  rec.onresult = e => {
    const busy = S.speaking || Date.now() - (S.speakEnd || 0) < 900;  // 답변을 읽어 주는 소리를 내 말로 착각하지 않게
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const r = e.results[i], alts = Array.from({ length: r.length }, (_, k) => r[k].transcript);
      if (busy) {  // 읽는 중에는 "그만/잠깐"만 알아듣고 읽기를 멈춘다(끼어들기)
        if (S.speaking && /(그만|멈춰|멈춰 줘|스톱|스탑|잠깐|조용|됐어|stop)/i.test(alts.join(" "))) { Speaker.stop(); buf.length = 0; cap("⏹ 읽기를 멈췄어요. 말씀하세요"); }
        continue; }
      const t = pickAlternative(alts, lastAssistant());
      if (r.isFinal && isEcho(t, Speaker.recent) && Date.now() - (S.speakEnd || 0) < 6000) { cap("🟢 듣는 중…"); continue; }  // 스피커 소리가 되돌아온 것
      if (!e.results[i].isFinal) { cap("🎤 " + [...buf, t].join(" ") + " …"); arm(); continue; }
      if (/^(취소|다시)$/.test(t)) { buf.length = 0; clearTimeout(timer); cap("↩ 모은 말을 지웠어요"); continue; }
      buf.push(t); cap(`📝 모으는 중: ${clean(buf.join(" "))}  (${(holdMs() / 1000)}초 조용하면 처리 · “끝”이라고 하면 바로 처리 · “취소”)`);
      /(전송|보내줘|끝)$/.test(t) ? flush() : arm();
    }
  };
  rec.onerror = e => { if (e.error === "no-speech") { cap("🟢 듣는 중… (소리가 안 들려요 — 마이크 입력 확인)"); return; }
    if (e.error === "not-allowed" || e.error === "service-not-allowed") { S.wakeOn = false; S.wakeMode = "off"; localStorage.setItem("jv_wakemode", "off"); cap("🔴 마이크 사용 불가: " + e.error); toast("마이크 권한이 필요합니다 (PC 브라우저의 127.0.0.1 주소에서만 동작)"); } };
  rec.onend = () => { S.rec = null; if (buf.length) flush(); cap(S.wakeOn ? "🔄 다시 연결 중…" : ""); if (S.wakeOn) setTimeout(() => startWake(SR), 400); };
  try { rec.start(); } catch (_) { S.rec = null; }
}
// 잡담/주변 소리를 걸러 내기 위한 간단한 필터(명령·요청·질문 어미가 있고 너무 짧지 않은 말)
function looksLikeCommand(t) {
  if (t.length < 3 || t.length > 200) return false;
  return /(해\s*줘|해줘|해\s*주세요|줘|주세요|해봐|해라|하자|켜|꺼|열어|닫아|찾아|알려|보여|만들|바꿔|변경|설정|설치|삭제|지워|실행|정리|확인|읽어|써\s*줘|해$|요\?$|까\?$|니\?$|나\?$|뭐|어디|언제|왜|어떻게|\?)/.test(t);
}
// 답변 읽어 주기: 답이 오는 대로 문장 단위로 읽는다. '---' 아래(화면 전용)·코드·도구 줄은 읽지 않는다.
const ttsOn = () => localStorage.getItem("jv_tts") === "1" && !!window.speechSynthesis;
const lastAssistant = () => { const l = document.querySelectorAll(".m.assistant"); return l.length ? (l[l.length - 1].dataset.raw || "") : ""; };
const Speaker = {
  mid: null, pos: 0, total: 0, capped: false, waited: false, recent: "", timer: null,
  voice() {  // 가장 자연스러운 한국어 목소리(Edge/WebView2 의 Natural, Chrome 의 Google) 우선
    const score = v => (/natural|neural/i.test(v.name) ? 4 : 0) + (/online|google/i.test(v.name) ? 2 : 0);
    return speechSynthesis.getVoices().filter(v => /^ko/i.test(v.lang)).sort((a, b) => score(b) - score(a))[0] || null; },
  say(text) {
    text = (text || "").replace(/([^.!?。,\s])[ \t]*\n+/g, "$1. ").replace(/\s+/g, " ").trim(); if (!text || !window.speechSynthesis) return;   // 줄이 바뀌면 한 박자 쉰다
    const v = this.voice(), beat = () => { this.beat = Date.now(); };
    for (const part of text.match(/[\s\S]*?[.!?。](?=\s|$)\s*|[\s\S]+$/g) || []) {   // 문장별로 나눠 읽는다(긴 글을 한 번에 넘기면 중간에 끊기는 브라우저가 있음)
      if (!part.trim()) continue;
      const u = new SpeechSynthesisUtterance(part.trim()); u.lang = "ko-KR"; if (v) u.voice = v; u.rate = 1.05; u.onstart = u.onend = beat;
      u.onerror = e => { beat(); if (e.error === "not-allowed" && !this.warned) { this.warned = true; toast("🔈 소리를 내려면 화면을 한 번 눌러 주세요"); } };
      speechSynthesis.speak(u); }
    this.recent = (this.recent + " " + text).slice(-600); S.speaking = true; beat();
    if (!this.timer) { let idle = 0; this.timer = setInterval(() => {   // 읽기가 끝났는지(또는 브라우저가 막았는지) 지켜본다
      if (Date.now() - this.beat > 25000) speechSynthesis.cancel();      // 아무 진행이 없으면 멈춘 것으로 보고 마이크를 다시 연다
      idle = (speechSynthesis.speaking || speechSynthesis.pending) ? 0 : idle + 1;
      if (idle >= 2) { clearInterval(this.timer); this.timer = null; S.speaking = false; S.speakEnd = Date.now();
        if (expectsAnswer(lastAssistant())) S.armedUntil = Date.now() + 12000; } }, 250); }   // 질문했으면 호출어 없이 바로 답할 수 있게
  },
  feed(mid, text, done) {
    if (!ttsOn() || !text) return;
    if (this.mid !== mid) { this.stop(); Object.assign(this, { mid, pos: 0, total: 0, capped: false, waited: false, recent: "" }); }
    if (this.capped) return;
    let part = nextSpeech(text, this.pos, done); this.pos += part.length;
    if (this.total + part.length > 600) { part = part.slice(0, Math.max(0, 600 - this.total)).replace(/[^.!?。\n]*$/, ""); this.capped = true; }
    if (part.trim()) { this.total += part.length; this.say(part); }
    else if (!done && !this.total && !this.waited && text.includes("🔧")) { this.waited = true; this.say("잠시만요, 확인해 볼게요."); }
    if (this.capped) this.say("나머지는 화면을 확인해 주세요.");
  },
  stop() { try { const ss = window.speechSynthesis; if (ss && (ss.speaking || ss.pending)) ss.cancel(); } catch (_) { } if (S.speaking) S.speakEnd = Date.now(); S.speaking = false; this.capped = true; },
};
const cap = t => { const c = document.getElementById("cap"); if (c) c.textContent = t; };
function stopWake() { S.wakeOn = false; const r = S.rec; S.rec = null; try { r?.stop(); } catch (_) { } }
const shownApprovals = new Set();
function showApproval(ev) {
  if (shownApprovals.has(ev.id)) return; shownApprovals.add(ev.id);
  const m = document.createElement("div"); m.className = "modal"; m.id = "ap_" + ev.id;
  m.innerHTML = `<div><h3>🛡 PC 작업 허용할까요?</h3><p class="mut">Claude가 이 PC에서 아래 작업을 하려고 합니다 (${esc(ev.tool)})</p><div class="log" style="max-height:30vh">${esc(ev.summary)}</div>
  <div class="row" style="margin-top:14px"><button class="pri grow" id="al">허용</button><button class="bad grow" id="dn">거부</button></div>
  <button class="ghost" id="tr" style="width:100%;margin-top:8px">허용 + 이 대화에서 30분간 묻지 않기</button>
  <p class="mut" style="margin:6px 0 0">위험한 시스템 명령(포맷·레지스트리 삭제 등)은 이 설정과 상관없이 항상 차단됩니다.</p></div>`;
  document.body.appendChild(m);
  const send = (allow, trust_minutes = 0) => { api("/approvals/" + ev.id, "POST", { allow, trust_minutes }).catch(e => toast("⚠ " + e.message)); m.remove(); };
  $("#al", m).onclick = () => send(true); $("#dn", m).onclick = () => send(false); $("#tr", m).onclick = () => send(true, 30);
  notify("Jarvis", "PC 작업 허용 확인이 필요합니다");
  if (ttsOn() && S.wakeOn) Speaker.say("승인이 필요한 작업이 있어요. 화면을 보고 허용 또는 거부라고 말해 주세요.");
}
function notify(t, b) { try { if (document.hidden && Notification.permission === "granted") new Notification(t, { body: b, icon: "/icon-192.png" }); } catch (_) { } }
const logLine = e => `<div class="${esc(e.kind)}">${esc(e.kind === "tool" ? "› " : "")}${esc(e.text)}</div>`;
const scrollMsgs = () => { const m = $(".msgs"); if (m) m.scrollTop = m.scrollHeight; };

function head(title, back, extra = "") {
  return `<header>${back ? `<button class="ghost" onclick="location.hash='${back}'">←</button>` : ""}<h1>${title}</h1>${extra}
  <span class="dot ${S.online ? "on" : ""}" id="dot" title="서버 연결"></span><button class="ghost" id="cfg">⚙</button></header>`;
}
function bindCfg() { const b = $("#cfg"); if (b) b.onclick = settingsModal; }

// ---------- 홈(프로젝트 목록)
function selectProject(pid) {  // 사용자가 직접 프로젝트를 고른다(고정)
  return api("/conversations/" + S.cur.cid, "PATCH", { project_id: pid, locked: true }).then(c => { Object.assign(S.cur.conv, c); renderSide(); });
}
function newProjectModal() {
  formModal("새 프로젝트 시작", `<label>프로젝트 이름</label><input id="f_name"><p class="mut">작업 폴더에 새 폴더와 git 저장소가 만들어집니다 (${esc(S.state.settings.workspace)}).</p>`,
    async () => { const p = await api("/projects", "POST", { name: $("#f_name").value, create: true }); S.cur.projects = await api("/projects"); await selectProject(p.id); });
}
function connectProjectModal() {
  formModal("기존 프로젝트 연결", `<div id="recent"></div><label>이름</label><input id="f_name"><label>폴더 경로</label><div class="row"><input id="f_path" class="grow" placeholder="C:\\Users\\...\\myproject"><button id="br" type="button">찾기</button></div><div id="dirs"></div><p class="mut">연결만 하며 파일은 바뀌지 않습니다. 수정은 항상 별도 브랜치에서 이루어집니다.</p>`,
    async () => { const p = await api("/projects", "POST", { name: $("#f_name").value, path: $("#f_path").value }); S.cur.projects = await api("/projects"); await selectProject(p.id); },
    async () => {
      $("#br").onclick = () => browse($("#f_path").value);
      const rf = await api("/recent-folders").catch(() => ({ host: "", folders: [] })), r = rf.folders;
      if (r.length) {
        $("#recent").innerHTML = `<label>이 PC(${esc(rf.host)})에서 Claude로 작업한 폴더 ${r.length}개 — 눌러서 선택</label><div class="dirs" style="max-height:34vh;overflow-y:auto">${r.map((x, i) => `<div data-i="${i}">${x.project_id ? "✅" : "📁"} <b>${esc(x.name)}</b> <span class="mut">· ${fmt(x.mtime)} · 대화 ${x.sessions}개</span>${x.title ? `<div class="mut">“${esc(x.title)}”</div>` : ""}<div class="mut" style="font-size:11px">${esc(x.path)}</div></div>`).join("")}</div>`;
        $("#recent").querySelectorAll("[data-i]").forEach(e => e.onclick = () => { const x = r[+e.dataset.i]; if (x.project_id) { document.querySelector(".modal")?.remove(); selectProject(x.project_id); return; } $("#f_path").value = x.path; $("#f_name").value = x.name; });
      } else $("#recent").innerHTML = `<p class="mut">이 PC(${esc(rf.host)})에서 Claude로 작업한 기록을 찾지 못했습니다. 아래 [찾기]로 폴더를 직접 고르세요.</p>`;
    });
}

// 오른쪽 패널: Claude가 추측한 프로젝트(틀리면 직접 수정) + 내 프로젝트 목록
function renderSide() {
  const el = $("#side"); if (!el || !S.cur) return;
  const { conv: c, projects } = S.cur, cur = projects.find(p => p.id === c.project_id);
  el.innerHTML = `<h4>🤖 Claude 추측 프로젝트</h4>
  <div class="card"><div class="row"><b class="grow" style="font-size:16px">${cur ? esc(cur.name) : "없음 (일반 대화)"}</b><span class="chip ${c.locked ? "warn" : "ok"}">${c.locked ? "🔒 내가 지정" : "🤖 자동 추측"}</span></div>
  <div class="mut">${esc(c.guess_reason || "대화를 시작하면 어떤 프로젝트 얘기인지 추측해서 여기에 보여 줘요")}</div>${cur ? `<div class="mut" style="font-size:11px">${esc(cur.path)}</div>` : ""}
  <label>틀렸나요? 직접 고르기</label>
  <select id="pickp"><option value="">없음 (일반 대화)</option>${projects.map(p => `<option value="${p.id}" ${p.id === c.project_id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select>
  ${c.locked ? `<button id="unlock" style="margin-top:8px;width:100%">🤖 다시 자동으로 추측하게 하기</button>` : ""}
  ${cur ? `<div class="row" style="margin-top:8px"><button class="grow" id="gt">🛠 작업 ${cur.active_tasks ? `(${cur.active_tasks})` : ""}</button><button class="grow" id="gm">🧠 기억</button></div>` : ""}</div>
  <h4>내 프로젝트 ${projects.length}개</h4>
  ${projects.map(p => `<div class="card click ${p.id === c.project_id ? "sel" : ""}" data-pid="${p.id}" style="padding:10px"><div class="row"><b class="grow">${esc(p.name)}</b>${p.active_tasks ? `<span class="chip run">작업 ${p.active_tasks}</span>` : ""}${p.git_ready ? "" : `<span class="chip warn">git 필요</span>`}${p.exists ? "" : `<span class="chip bad">폴더 없음</span>`}<button class="ghost xs" data-del="${p.id}" title="연결 해제 (폴더·파일은 그대로)">✕</button></div><div class="mut" style="font-size:11px">${esc(p.path)}</div></div>`).join("") || `<p class="mut">아직 프로젝트가 없어요. 아래에서 만들거나 연결하세요.</p>`}
  <div class="row" style="margin-top:6px"><button id="newp" class="pri grow">＋ 새 프로젝트</button><button id="addp" class="grow">📁 기존 연결</button></div>`;
  $("#pickp").onchange = e => act(() => selectProject(e.target.value ? +e.target.value : null));
  $("#unlock")?.addEventListener("click", () => act(() => api("/conversations/" + c.id, "PATCH", { project_id: null, locked: false }).then(x => { Object.assign(S.cur.conv, x); renderSide(); }), "다시 자동으로 추측해요"));
  $("#gt")?.addEventListener("click", () => location.hash = `#/p/${cur.id}/tasks`);
  $("#gm")?.addEventListener("click", () => location.hash = `#/p/${cur.id}/memory`);
  el.querySelectorAll("[data-pid]").forEach(d => d.onclick = () => act(() => selectProject(+d.dataset.pid)));
  el.querySelectorAll("[data-del]").forEach(b => b.onclick = e => {
    e.stopPropagation(); const p = projects.find(x => x.id === +b.dataset.del);
    if (!confirm(`'${p.name}' 연결을 해제할까요?\n폴더와 파일은 그대로 남고, Jarvis 목록에서만 빠집니다.`)) return;
    act(async () => { await api("/projects/" + p.id, "DELETE"); route(); }, "연결 해제됨");
  });
  $("#newp").onclick = newProjectModal; $("#addp").onclick = connectProjectModal;
}

// 홈 = 전체 대화(프로젝트 구분 없이 말하면 Claude가 프로젝트를 판별·정리·작업·반영)
async function homeView(app, cid) {
  const [convs, projects] = await Promise.all([api("/conversations"), api("/projects")]).catch(e => { toast("⚠ " + e.message); return [[], []]; });
  if (!cid) { cid = convs[0]?.id || (await api("/conversations", "POST")).id; location.replace(`#/c/${cid}`); return; }
  const c = await act(() => api("/conversations/" + cid)); if (!c) { location.replace("#/"); return; }
  api("/approvals").then(l => l.forEach(showApproval)).catch(() => { });
  S.cur = { cid, conv: c, projects };
  const streaming = c.messages.some(m => m.status === "streaming");
  const hadFocus = document.activeElement?.id === "in";  // 답변 도착 등으로 다시 그려도 입력 중이던 글/커서 유지
  app.innerHTML = head("Jarvis") + `<main style="padding:0;overflow:hidden"><div class="split"><section class="chatcol"><div class="chat">
    <div class="row" style="padding:8px 14px;border-bottom:1px solid var(--line)"><select id="cv" class="grow">${convs.map(x => `<option value="${x.id}" ${x.id === cid ? "selected" : ""}>${esc(x.title)}${x.project_name ? " · " + esc(x.project_name) : ""}</option>`).join("")}</select>
      <button id="nc" title="새 대화">＋</button><button id="dc" class="bad" title="이 대화 삭제">🗑</button></div>
    <div class="row" style="padding:6px 14px;border-bottom:1px solid var(--line)"><select id="modesel" style="width:auto" title="자비스: Claude Code처럼 직접 찾아보고 실행 / 대화만: 도구 없이 빠른 대화(사용량 적음)"><option value="auto">🤖 자비스(알아서 처리)</option><option value="chat">💬 대화만(가볍게)</option></select>
      <button id="talk" class="ghost" style="display:none" title="말로 묻고 소리로 듣는 대화 모드 (항상 듣기 + 답변 읽기)"></button><button id="vmore" class="ghost" title="음성 세부 설정 (듣기 방식 · 읽기 · 기다리는 시간)">⋯</button><span id="vopts" style="display:none"><button id="wake" class="ghost" style="display:none">🎧 음성 대기: 꺼짐</button><button id="tts" class="ghost" style="display:none"></button><select id="hold" title="말을 멈추고 몇 초 뒤에 처리할지" style="width:auto"><option value="1.5">1.5초</option><option value="2.5">2.5초</option><option value="4">4초</option><option value="6">6초</option></select></span><span id="cap" class="mut grow"></span></div>
    <div class="msgs">${c.messages.map(m => `<div class="m ${m.role} ${m.status === "error" ? "err" : ""}" data-mid="${m.id}" data-raw="${esc(m.content)}">${md(m.content) || (m.status === "streaming" ? "…" : "")}${m.status === "error" && !m.content ? '<div class="mut">⚠ 중단/오류</div>' : ""}</div>`).join("") || `<p class="mut">그냥 말씀하세요. 어떤 프로젝트 얘기인지 제가 알아서 판단하고, 수정이 필요하면 정리해서 작업까지 진행할게요. (예: “G3D_exe에서 로그 저장 기능 추가해줘”)</p>`}</div>
    <div id="atts" class="atts"></div><div class="composer"><button id="clip" title="이미지 첨부 (붙여넣기 Ctrl+V · 끌어놓기도 됨)">📎</button><input type="file" id="filein" accept="image/*" multiple hidden><textarea id="in" rows="1" placeholder="${FINE ? "메시지 (Enter 전송 · Shift+Enter 줄바꿈)" : "메시지"}"></textarea><button id="mic" title="음성 입력" style="display:none">🎤</button><button class="pri" id="send">${streaming ? "■" : "전송"}</button></div></div></section>
    <aside class="side" id="side"></aside></div></main>`;
  bindCfg(); renderSide(); scrollMsgs();
  $("#cv").onchange = e => location.hash = `#/c/${e.target.value}`;
  $("#nc").onclick = () => act(async () => { const n = await api("/conversations", "POST"); location.hash = `#/c/${n.id}`; });
  $("#dc").onclick = () => confirm("이 대화를 삭제할까요? (프로젝트와 작업은 그대로)") && act(async () => { await api("/conversations/" + cid, "DELETE"); location.hash = "#/"; });
  const ms = $("#modesel"); ms.value = localStorage.getItem("jv_mode") === "chat" ? "chat" : "auto"; ms.onchange = () => localStorage.setItem("jv_mode", ms.value);
  const send = () => {
    if (streaming) { Speaker.stop(); return act(() => api(`/conversations/${cid}/stop`, "POST")); }
    const t = $("#in").value.trim(), att = S.att[cid] || [];
    if (att.some(a => !a.file)) return toast("이미지를 올리는 중이에요. 잠시만요");
    if (!t && !att.length) return;
    S.draft[cid] = ""; $("#in").value = ""; S.att[cid] = []; paintAtt(); Speaker.stop();
    const voice = !!S.viaVoice; S.viaVoice = false;
    act(async () => { await api(`/conversations/${cid}/messages`, "POST", { content: t, mode: ms.value, images: att.map(a => a.file), voice, speak: ttsOn() }); route(); return true; })
      .then(r => { if (r === undefined && !$("#in")?.value) { S.draft[cid] = t; S.att[cid] = att; if ($("#in")) { $("#in").value = t; paintAtt(); } } });  // 실패 시 복구
  };
  const inp = $("#in");
  // 이미지 첨부: 붙여넣기 / 끌어놓기 / 📎(휴대폰은 사진·카메라)
  const paintAtt = () => { const box = $("#atts"); if (!box) return; const l = S.att[cid] || [];
    box.innerHTML = l.map((a, i) => `<div class="att-item"><img src="${a.preview}"><button class="ghost xs" data-rm="${i}" title="빼기">✕</button>${a.file ? "" : '<span class="att-wait">올리는 중…</span>'}</div>`).join("");
    box.querySelectorAll("[data-rm]").forEach(b => b.onclick = () => { l.splice(+b.dataset.rm, 1); paintAtt(); }); };
  const addFiles = files => { for (const f of files) { if (!f.type.startsWith("image/")) continue;
    const a = { preview: URL.createObjectURL(f), file: "" }; (S.att[cid] = S.att[cid] || []).push(a); paintAtt();
    shrink(f).then(data => api("/uploads", "POST", { name: f.name, data })).then(r => { a.file = r.file; paintAtt(); })
      .catch(e => { toast("⚠ 이미지 첨부 실패: " + e.message); S.att[cid] = (S.att[cid] || []).filter(x => x !== a); paintAtt(); }); } };
  inp.addEventListener("paste", e => { const fs = [...(e.clipboardData?.files || [])].filter(f => f.type.startsWith("image/")); if (fs.length) { e.preventDefault(); addFiles(fs); } });
  const col = $(".chatcol");
  col.addEventListener("dragover", e => { if ([...(e.dataTransfer?.items || [])].some(i => i.kind === "file")) { e.preventDefault(); col.classList.add("drop"); } });
  col.addEventListener("dragleave", e => { if (e.target === col || !col.contains(e.relatedTarget)) col.classList.remove("drop"); });
  col.addEventListener("drop", e => { col.classList.remove("drop"); if (e.dataTransfer?.files?.length) { e.preventDefault(); addFiles(e.dataTransfer.files); } });
  $("#clip").onclick = () => $("#filein").click(); $("#filein").onchange = e => { addFiles(e.target.files); e.target.value = ""; };
  paintAtt();
  const grow = () => { inp.style.height = "auto"; inp.style.height = Math.min(inp.scrollHeight, 160) + "px"; };
  inp.value = S.draft[cid] || ""; grow();
  inp.oninput = () => { S.draft[cid] = inp.value; grow(); if (S.speaking) Speaker.stop(); };
  if (!streaming && S.queued) { const q = S.queued; S.queued = ""; setTimeout(() => window._jvSend?.(q, { voice: true }), 300); }
  if (hadFocus || (FINE && !S.wakeOn)) { inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length); }
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (SR) { const mic = $("#mic"); mic.style.display = ""; let rec = null;
    mic.onclick = () => { if (rec) { rec.stop(); return; } rec = new SR(); rec.lang = "ko-KR"; rec.interimResults = true; rec.continuous = false;
      const base = $("#in").value; mic.textContent = "⏺";
      let heard = ""; rec.maxAlternatives = 3;
      rec.onresult = e => { heard = [...e.results].map(r => r.isFinal ? pickAlternative(Array.from({ length: r.length }, (_, k) => r[k].transcript), lastAssistant()) : r[0].transcript).join(""); $("#in").value = base + heard; };
      rec.onerror = e => toast("음성 인식 오류: " + e.error + (e.error === "not-allowed" ? " (마이크 권한/보안 연결 필요)" : ""));
      rec.onend = () => { rec = null; mic.textContent = "🎤"; if (heard && $("#in")) { $("#in").value = S.draft[cid] = base + fixSpeech(heard, lastAssistant()); S.viaVoice = true; } }; rec.start(); }; }
  if (window.speechSynthesis) { const tb = $("#tts"); tb.style.display = "";
    const paintT = () => tb.textContent = localStorage.getItem("jv_tts") === "1" ? "🔊 답변 읽기: 켜짐" : "🔈 답변 읽기: 꺼짐"; paintT();
    tb.onclick = () => { const on = localStorage.getItem("jv_tts") !== "1"; localStorage.setItem("jv_tts", on ? "1" : "0"); if (!on) Speaker.stop(); paintT(); S.paintTalk?.(); }; }
  const vo = $("#vopts"), showV = () => vo.style.display = localStorage.getItem("jv_vopts") === "1" ? "contents" : "none"; showV();
  $("#vmore").onclick = () => { localStorage.setItem("jv_vopts", localStorage.getItem("jv_vopts") === "1" ? "0" : "1"); showV(); };
  const hs = $("#hold"); hs.value = localStorage.getItem("jv_hold") || "2.5"; hs.onchange = () => localStorage.setItem("jv_hold", hs.value);
  window._jvSend = (t, o) => { if (streaming) { S.queued = (S.queued ? S.queued + " " : "") + t; cap("⏳ 답변이 끝나면 이어서 보낼게요: " + S.queued); return; } const keep = S.draft[cid] || ""; $("#in").value = t; S.viaVoice = !!o?.voice; send(); if (keep) { S.draft[cid] = keep; } };
  if (SR) { const wb = $("#wake"); wb.style.display = ""; const LABEL = { off: "🎧 음성 대기: 꺼짐", wake: "🎧 음성 대기: 호출어(“자비스, …”)", all: "🎧 음성 대기: 항상 듣기(호출어 없이)" };
    const paint = () => { wb.textContent = LABEL[S.wakeMode]; S.paintTalk?.(); };
    S.wakeMode = localStorage.getItem("jv_wakemode") || "off"; if (S.wakeMode === "always") S.wakeMode = "all"; paint();
    wb.onclick = () => { S.wakeMode = { off: "wake", wake: "all", all: "off" }[S.wakeMode]; localStorage.setItem("jv_wakemode", S.wakeMode); paint();
      S.wakeOn = S.wakeMode !== "off"; S.wakeOn ? startWake(SR) : stopWake(); };
    if (S.wakeMode !== "off") { S.wakeOn = true; startWake(SR); }
    if (window.speechSynthesis) { const kb = $("#talk"); kb.style.display = "";   // 대화 모드 = 항상 듣기 + 답변 읽기
      const on = () => S.wakeMode === "all" && ttsOn();
      S.paintTalk = () => { const b = $("#talk"); if (b) { b.textContent = on() ? "🗣 대화 모드: 켜짐" : "🗣 대화 모드"; b.classList.toggle("on", on()); } }; S.paintTalk();
      kb.onclick = () => { const to = !on(); S.wakeMode = to ? "all" : "off"; localStorage.setItem("jv_wakemode", S.wakeMode); localStorage.setItem("jv_tts", to ? "1" : "0");
        S.wakeOn = to; paint(); $("#tts").textContent = to ? "🔊 답변 읽기: 켜짐" : "🔈 답변 읽기: 꺼짐";
        if (to) { startWake(SR); Speaker.mid = null; Speaker.capped = false; Speaker.say("네, 말씀하세요."); } else { stopWake(); Speaker.stop(); cap(""); } }; } }
  $("#send").onclick = send;
  inp.onkeydown = e => {
    if (e.key !== "Enter" || e.isComposing || e.keyCode === 229) return;  // 한글 조합 중 Enter 는 무시(글자 잘림 방지)
    if (e.ctrlKey || e.metaKey || (FINE && !e.shiftKey)) { e.preventDefault(); send(); }
  };
}
async function browse(path) {
  const d = await act(() => api("/browse?path=" + encodeURIComponent(path || "")));
  if (!d) return;
  $("#f_path").value = d.path; if (!$("#f_name").value) $("#f_name").value = d.path.split(/[\\/]/).filter(Boolean).pop() || "";
  $("#dirs").innerHTML = `<div class="dirs"><div class="crumb" data-p="${esc(d.parent)}">⬆ 상위 폴더</div>${d.dirs.map(n => `<div data-p="${esc(d.path.replace(/[\\/]$/, "") + (d.path.includes("\\") ? "\\" : "/") + n)}">📁 ${esc(n)}</div>`).join("")}</div>`;
  $("#dirs").querySelectorAll("[data-p]").forEach(e => e.onclick = () => browse(e.dataset.p));
}

function formModal(title, body, onOk, onMount) {
  const m = document.createElement("div"); m.className = "modal";
  m.innerHTML = `<div><h3>${title}</h3>${body}<div class="row" style="margin-top:16px"><button class="pri grow" id="ok">확인</button><button class="grow" id="cx">취소</button></div></div>`;
  document.body.appendChild(m); const close = () => m.remove();
  m.onclick = e => { if (e.target === m) close(); }; $("#cx", m).onclick = close;
  $("#ok", m).onclick = async () => { const b = $("#ok", m); b.disabled = true; try { await onOk(); close(); } catch (e) { toast("⚠ " + e.message); b.disabled = false; } };
  onMount?.(m); return m;
}

function settingsModal() {
  const s = S.state.settings, st = S.state;
  const opt = (a, v) => a.map(x => `<option ${x === v ? "selected" : ""}>${x}</option>`).join("");
  formModal("설정", `<label>대화(기획) 모델</label><select id="s_chat">${opt(st.chat_models, s.chat_model)}</select>
  <label>구현 모델 (기본값 · 작업마다 바꿀 수 있음)</label><select id="s_impl">${opt(st.impl_models, s.impl_model)}</select>
  <label>구현 노력(effort) 기본값</label><select id="s_eff">${opt(st.efforts, s.effort)}</select>
  <label>새 프로젝트 작업 폴더</label><input id="s_ws" value="${esc(s.workspace)}">
  <label>에이전트 최대 턴</label><input id="s_turns" type="number" min="5" max="300" value="${s.max_turns}">
  <label>검증 실패 시 자동 수정 라운드</label><input id="s_fix" type="number" min="0" max="5" value="${s.fix_rounds}">
  <label>자율 수준 (대화만 하면 Jarvis가 어디까지 알아서 할지)</label><select id="s_auto"><option value="suggest" ${s.autonomy === "suggest" ? "selected" : ""}>제안만 — 정리해 주고 내가 [명세서]로 시작</option><option value="auto" ${s.autonomy === "auto" ? "selected" : ""}>자동 — 작업까지 알아서 시작, 반영(병합)은 내가 확인 (권장)</option><option value="full" ${s.autonomy === "full" ? "selected" : ""}>완전 자동 — 검증 통과하면 자동으로 반영까지</option></select>
  <label><input type="checkbox" id="s_plan" style="width:auto" ${s.require_plan_approval ? "checked" : ""}> 구현 전에 계획 승인 받기 (권장)</label>
  <div class="hr"></div><label>다른 PC 연결 <span class="mut">— 다른 PC에서 하던 작업도 찾아서 이어 갑니다 (그 PC에도 Jarvis가 켜져 있어야 함)</span></label>
  <div id="peers" class="mut">불러오는 중…</div>
  <div class="row"><input id="pe_url" class="grow" placeholder="다른 PC 주소 (예: 192.168.0.12:8765)"><button id="pe_find" type="button" title="같은 네트워크에서 Jarvis 찾기">🔍 찾기</button></div>
  <div class="row"><input id="pe_tok" class="grow" type="password" placeholder="그 PC의 접속 토큰"><button id="pe_add" type="button">연결</button></div>
  <div class="hr"></div><button id="upd">⬆ 업데이트 확인</button> <button id="notif">🔔 알림 허용</button> <button class="bad" id="logout">로그아웃</button>`,
    async () => {
      S.state.settings = await api("/settings", "PUT", {
        chat_model: $("#s_chat").value, impl_model: $("#s_impl").value, effort: $("#s_eff").value, workspace: $("#s_ws").value,
        autonomy: $("#s_auto").value, max_turns: +$("#s_turns").value, fix_rounds: +$("#s_fix").value, require_plan_approval: $("#s_plan").checked
      }); toast("저장됨");
    },
    () => {
      $("#logout").onclick = () => { localStorage.removeItem("jv_token"); S.token = ""; S.state = null; location.reload(); };
      $("#upd").onclick = async () => {
        const r = await act(() => api("/update")); if (!r) return;
        if (r.dev) return toast("개발용 폴더라 자동 업데이트를 하지 않습니다");
        if (!r.available) return toast("최신 버전입니다 (" + r.current + ")");
        if (!confirm(`새 버전이 있습니다 (${r.current} → ${r.latest}). 업데이트하고 다시 시작할까요?`)) return;
        const u = await act(() => api("/update", "POST")); if (u?.updated) { toast("업데이트 중… 잠시 후 자동으로 다시 연결됩니다"); setTimeout(() => location.reload(), 8000); }
      };
      $("#notif").onclick = () => Notification.requestPermission().then(r => toast("알림: " + r));
      const paintPeers = async () => { const box = $("#peers"); if (!box) return; const r = await api("/peers").catch(() => null); if (!r || !$("#peers")) return;
        box.innerHTML = `<div>이 PC: <b>${esc(r.me.host)}</b> · 주소 <code>${esc(r.me.url.replace("http://", ""))}</code> · <a href="#" id="pe_show" style="color:var(--acc)">토큰 보기</a> <span class="mut">(다른 PC에서 연결할 때 입력)</span></div>` +
          (r.peers.map(p => `<div class="row" style="margin-top:4px"><span class="grow">🖥 <b>${esc(p.name)}</b> <span class="mut">${esc(p.url.replace("http://", ""))}</span> ${p.online ? '<span class="chip ok">켜짐</span>' : '<span class="chip">꺼져 있음</span>'}</span><button class="ghost xs bad" data-pe="${p.id}" title="연결 해제">✕</button></div>`).join("") || `<div style="margin-top:4px">아직 연결된 PC가 없습니다.</div>`);
        $("#pe_show").onclick = e => { e.preventDefault(); prompt("이 PC의 접속 토큰 (다른 PC의 Jarvis 설정에 입력하세요)", S.token); };
        box.querySelectorAll("[data-pe]").forEach(b => b.onclick = () => act(async () => { await api("/peers/" + b.dataset.pe, "DELETE"); paintPeers(); }, "연결 해제됨")); };
      paintPeers();
      $("#pe_find").onclick = async () => { toast("같은 네트워크에서 찾는 중…"); const l = await act(() => api("/peers/discover")); if (!l) return;
        if (!l.length) return toast("찾지 못했어요. 그 PC에서 Jarvis가 켜져 있는지 확인하거나 주소를 직접 입력하세요");
        $("#pe_url").value = l[0].url.replace("http://", ""); toast(`찾음: ${l.map(x => x.host).join(", ")} — 그 PC의 토큰을 입력하고 [연결]`); $("#pe_tok").focus(); };
      $("#pe_add").onclick = () => act(async () => { const r = await api("/peers", "POST", { url: $("#pe_url").value, token: $("#pe_tok").value });
        $("#pe_url").value = $("#pe_tok").value = ""; paintPeers(); toast(`🖥 ${r.name} PC 연결됨` + (r.mutual === true ? " (서로 연결)" : "")); });
    });
}

// ---------- 프로젝트 화면
async function projectView(app, pid, tab, cid) {
  const projects = await act(() => api("/projects")) || []; const p = projects.find(x => x.id === pid);
  if (!p) { location.hash = "#/"; return; }
  const tabs = [["tasks", "🛠 작업"], ["memory", "🧠 기억"]];
  app.innerHTML = head(esc(p.name), "#/") + `<main id="body" style="padding:0"></main>` +
    `<nav class="tabs">${tabs.map(([k, l]) => `<a href="#/p/${pid}/${k}" class="${k === tab ? "on" : ""}">${l}</a>`).join("")}</nav>`;
  bindCfg(); const body = $("#body");
  if (!p.git_ready) body.insertAdjacentHTML("beforebegin", `<div class="card" style="margin:10px;border-color:var(--warn)">이 폴더는 아직 git 저장소가 아니거나 커밋이 없습니다. 안전한 수정을 위해 현재 상태를 첫 스냅샷으로 저장해야 합니다. <button id="ig">git 초기화</button></div>`);
  $("#ig")?.addEventListener("click", () => act(async () => { await api(`/projects/${pid}/init-git`, "POST"); route(); }, "초기화됨"));
  if (tab === "tasks") return tasksTab(body, p);
  return memoryTab(body, p);
}

const lines = a => (a || []).join("\n"), unlines = s => s.split("\n").map(x => x.trim()).filter(Boolean);
function specModal(p, cid, sp) {
  const st = S.state, s = st.settings, opt = (a, v) => a.map(x => `<option ${x === v ? "selected" : ""}>${x}</option>`).join("");
  formModal("작업 명세서 확인", `
  ${sp.open_questions?.length ? `<div class="card" style="border-color:var(--warn)"><b>아직 결정되지 않은 점</b><br>${sp.open_questions.map(q => "• " + esc(q)).join("<br>")}<div class="mut">대화에서 먼저 정하면 더 정확해집니다.</div></div>` : ""}
  <label>제목</label><input id="sp_title" value="${esc(sp.title)}"><label>목표</label><textarea id="sp_goal">${esc(sp.goal)}</textarea>
  <label>대상 범위 (한 줄에 하나)</label><textarea id="sp_scope">${esc(lines(sp.scope))}</textarea>
  <label>구현 단계</label><textarea id="sp_steps">${esc(lines(sp.steps))}</textarea>
  <label>완료 조건</label><textarea id="sp_acc">${esc(lines(sp.acceptance))}</textarea>
  <label>건드리면 안 되는 것</label><textarea id="sp_out">${esc(lines(sp.out_of_scope))}</textarea>
  <label>검증 명령 (예: pytest -q / npm test)</label><input id="sp_test" value="${esc(sp.test_command || p.test_command || "")}">
  <div class="hr"></div><div class="row"><div class="grow"><label>구현 모델</label><select id="sp_model">${opt(st.impl_models, s.impl_model)}</select></div>
  <div class="grow"><label>노력(effort)</label><select id="sp_eff">${opt(st.efforts, s.effort)}</select></div></div>
  <label><input type="checkbox" id="sp_plan" style="width:auto" ${s.require_plan_approval ? "checked" : ""}> 구현 전에 계획 승인받기</label>
  <p class="mut">작업은 격리된 브랜치에서 진행되며, 결과 diff를 승인해야 원본에 반영됩니다.</p>`,
    async () => {
      const spec = { title: $("#sp_title").value, goal: $("#sp_goal").value, scope: unlines($("#sp_scope").value), steps: unlines($("#sp_steps").value),
        acceptance: unlines($("#sp_acc").value), out_of_scope: unlines($("#sp_out").value), test_command: $("#sp_test").value.trim() };
      const t = await api("/tasks", "POST", { project_id: p.id, conv_id: cid, spec, model: $("#sp_model").value, effort: $("#sp_eff").value, require_plan: $("#sp_plan").checked });
      location.hash = `#/t/${t.id}`;
    });
  $(".modal .row button#ok").textContent = "작업 시작";
}

const HINT = { queued: "같은 프로젝트의 앞선 작업이 끝나길 기다리는 중이거나 시작 전입니다. 필요 없으면 ‘삭제’", planning: "AI가 코드를 읽고 계획을 세우는 중", plan_review: "👉 계획을 확인하고 승인해 주세요", executing: "AI가 구현 중", verifying: "검증 명령 실행 중", review: "👉 변경 내용을 확인하고 병합/폐기해 주세요", failed: "실패했습니다. 열어서 ‘다시 시도’ 또는 삭제" };
async function tasksTab(body, p) {
  const ts = await api(`/projects/${p.id}/tasks`);
  body.style.padding = "14px";
  const done = ts.filter(t => ["discarded", "cancelled", "failed", "merged"].includes(t.status)).length;
  body.innerHTML = (done ? `<div class="row" style="margin-bottom:10px"><button id="clr">🧹 끝난 작업 ${done}개 모두 지우기</button></div>` : "") +
    (ts.map(t => `<div class="card click" data-id="${t.id}"><div class="row"><b class="grow">${esc(t.title)}</b>${chip(t.status)}<button class="ghost bad" data-del="${t.id}" title="삭제">🗑 삭제</button></div>
    <div class="mut">${esc(t.model)} · ${esc(t.effort)} · ${fmt(t.created)}${t.cost ? ` · $${t.cost.toFixed(2)}` : ""}</div>${HINT[t.status] ? `<div class="mut">${HINT[t.status]}</div>` : ""}${t.error ? `<div style="color:var(--bad)">${esc(t.error)}</div>` : ""}</div>`).join("")
    || `<p class="mut">작업이 없습니다. 대화에서 [명세서]를 눌러 시작하세요.</p>`);
  body.querySelectorAll(".card.click").forEach(c => c.onclick = () => location.hash = `#/t/${c.dataset.id}`);
  body.querySelectorAll("[data-del]").forEach(b => b.onclick = e => { e.stopPropagation(); const t = ts.find(x => x.id == b.dataset.del);
    const warn = ["review", "plan_review", "executing", "planning", "verifying"].includes(t.status) ? "\n(진행 중/미반영 변경은 사라집니다. 원본 프로젝트는 그대로입니다)" : "";
    if (confirm(`'${t.title}' 작업을 삭제할까요?${warn}`)) act(() => api("/tasks/" + t.id, "DELETE"), "삭제됨").then(route); });
  $("#clr")?.addEventListener("click", () => confirm(`끝난 작업 ${done}개를 지울까요? (병합된 기록 포함, 원본 프로젝트는 그대로)`) && act(() => api(`/projects/${p.id}/tasks/clear`, "POST"), "정리됨").then(route));
}

async function memoryTab(body, p) {
  body.style.padding = "14px";
  body.innerHTML = `<p class="mut">Jarvis가 이 프로젝트를 이해하는 데 쓰는 기억입니다. 대화·구현 에이전트 모두 이 내용을 읽습니다. 직접 고칠 수 있습니다.</p>
  <textarea id="mem" style="min-height:42vh">${esc(p.memory)}</textarea><label>기본 검증 명령</label><input id="tc" value="${esc(p.test_command)}" placeholder="예: pytest -q">
  <div class="row" style="margin-top:12px"><button class="pri" id="sv">저장</button><button id="fromchat">💬 최근 대화로 갱신 제안</button><span class="grow"></span><button class="bad" id="rm">연결 해제</button></div>`;
  $("#sv").onclick = () => act(() => api(`/projects/${p.id}`, "PATCH", { memory: $("#mem").value, test_command: $("#tc").value }), "저장됨");
  $("#fromchat").onclick = async () => {
    const cs = await api(`/projects/${p.id}/conversations`); if (!cs[0]) return toast("대화가 없습니다");
    toast("정리 중…"); const r = await act(() => api(`/conversations/${cs[0].id}/memory`, "POST")); if (r) { $("#mem").value = r.memory; toast("제안됨 — 확인 후 저장하세요"); }
  };
  $("#rm").onclick = () => confirm("연결만 해제합니다(폴더/파일은 그대로). 계속할까요?") && act(async () => { await api(`/projects/${p.id}`, "DELETE"); location.hash = "#/"; });
}

// ---------- 작업 상세
function diffHtml(d) {
  return esc(d).split("\n").map(l => l.startsWith("diff --git") ? `<span class="f">${l}</span>` : l.startsWith("@@") ? `<span class="h">${l}</span>`
    : l.startsWith("+") && !l.startsWith("+++") ? `<span class="a">${l}</span>` : l.startsWith("-") && !l.startsWith("---") ? `<span class="d">${l}</span>` : l).join("\n");
}
async function taskView(app, tid) {
  const t = await act(() => api("/tasks/" + tid)); if (!t) return;
  const sp = t.spec, li = a => (a || []).map(x => `<li>${esc(x)}</li>`).join("") || "<li class='mut'>없음</li>";
  app.innerHTML = head(esc(t.title), `#/p/${t.project_id}/tasks`) + `<main>
  <div class="card"><div class="row">${chip(t.status)}<span class="mut grow">${esc(t.model)} · effort ${esc(t.effort)} · ${esc(t.branch)}${t.cost ? ` · $${t.cost.toFixed(2)}` : ""}</span></div>
  ${t.error ? `<p style="color:var(--bad)">${esc(t.error)}</p>` : ""}
  <div class="row" id="btns" style="margin-top:8px"></div></div>
  ${t.status === "plan_review" ? `<div class="card"><b>구현 계획</b><div class="plan">${md(t.plan)}</div><label>계획 수정 요청 (선택)</label><textarea id="fb"></textarea></div>` : ""}
  ${t.status === "review" ? `<div class="card"><b>에이전트 보고</b><div class="plan">${md(t.summary)}</div>${t.test_result ? `<div class="hr"></div><b>검증</b><div class="plan">${esc(t.test_result)}</div>` : ""}</div>
     <div class="card"><b>변경 사항</b><div id="dv" class="mut">불러오는 중…</div><label>추가 수정 요청 (선택)</label><textarea id="fb"></textarea></div>` : ""}
  <div class="card"><b>명세</b><p>${esc(sp.goal)}</p><b class="mut">대상</b><ul>${li(sp.scope)}</ul><b class="mut">완료 조건</b><ul>${li(sp.acceptance)}</ul><b class="mut">건드리지 말 것</b><ul>${li(sp.out_of_scope)}</ul>${sp.test_command ? `<code>${esc(sp.test_command)}</code>` : ""}</div>
  ${["merged", "discarded"].includes(t.status) && t.summary ? `<div class="card"><b>보고</b><div class="plan">${md(t.summary)}</div></div>` : ""}
  <div class="card"><b>진행 로그</b><div class="log" id="log" data-tid="${t.id}">${t.events.map(logLine).join("")}</div></div></main>`;
  bindCfg(); const lg = $("#log"); lg.scrollTop = lg.scrollHeight;
  const btn = (label, cls, fn) => { const b = document.createElement("button"); b.className = cls; b.textContent = label; b.onclick = () => act(fn).then(route); $("#btns").appendChild(b); };
  const fb = () => ($("#fb")?.value || "").trim();
  if (ACTIVE.includes(t.status)) btn("■ 취소", "bad", () => api(`/tasks/${tid}/cancel`, "POST"));
  if (t.status === "plan_review") {
    btn("✅ 계획 승인 · 구현 시작", "pri", () => api(`/tasks/${tid}/approve-plan`, "POST"));
    btn("계획 다시 세우기", "", () => fb() ? api(`/tasks/${tid}/revise-plan`, "POST", { text: fb() }) : Promise.reject(new Error("수정 요청을 입력하세요")));
    btn("폐기", "bad", () => api(`/tasks/${tid}/discard`, "POST"));
  }
  if (t.status === "review") {
    btn("✅ 원본에 병합", "pri", () => confirm("검토한 변경을 프로젝트에 병합합니다. 계속할까요?") ? api(`/tasks/${tid}/merge`, "POST").then(r => { if (r.syncing) toast("먼저 반영된 다른 변경과 겹쳐서, 자동으로 맞춘 뒤 병합합니다"); return r; }) : Promise.reject(new Error("취소됨")));
    btn("추가 수정 요청", "", () => fb() ? api(`/tasks/${tid}/request-changes`, "POST", { text: fb() }) : Promise.reject(new Error("요청 내용을 입력하세요")));
    btn("폐기", "bad", () => api(`/tasks/${tid}/discard`, "POST"));
    api(`/tasks/${tid}/diff`).then(d => { $("#dv").innerHTML = d.files.length ? `<div class="mut">${d.files.map(esc).join(" · ")}</div><pre class="mut">${esc(d.stat)}</pre><div class="diff">${diffHtml(d.diff)}</div>` : "변경된 파일이 없습니다."; }).catch(e => $("#dv").textContent = e.message);
  }
  if (t.status === "failed") { btn("↻ 다시 시도", "pri", () => api(`/tasks/${tid}/retry`, "POST")); btn("폐기", "bad", () => api(`/tasks/${tid}/discard`, "POST")); }
  if (t.status === "cancelled") btn("폐기", "bad", () => api(`/tasks/${tid}/discard`, "POST"));
  { const b = document.createElement("button"); b.className = "bad"; b.textContent = "🗑 삭제"; b.onclick = () => confirm("이 작업을 완전히 삭제할까요?") && act(() => api("/tasks/" + tid, "DELETE")).then(() => location.hash = `#/p/${t.project_id}/tasks`); $("#btns").appendChild(b); }
}

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => { });
route();
