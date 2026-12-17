// 음성 인식 결과 보정 + 소리로 읽을 문장 뽑기. 순수 함수라 node 로 테스트한다(tests/voice_test.js).
"use strict";
const KNUM = { 일: 1, 이: 2, 삼: 3, 사: 4, 오: 5, 육: 6, 칠: 7, 팔: 8, 구: 9, 십: 10 };
const NSUF = "(이요|으로요|으로|이야|입니다|이에요|요|이|을|로)?";

// 직전 Jarvis 답에 있던 번호 선택지(1. 2. / 1번) 목록
function optionNumbers(lastAssistant) {
  const out = new Set(), t = lastAssistant || "";
  for (const m of t.matchAll(/(?:^|\n)\s*(\d{1,2})[.)]\s/g)) out.add(+m[1]);
  for (const m of t.matchAll(/(\d{1,2})\s*번/g)) out.add(+m[1]);
  return out;
}
function hasOptions(lastAssistant) { return optionNumbers(lastAssistant).size > 0; }
// 답을 기다리는 중인지(선택지를 줬거나 질문으로 끝났거나) — 이때는 "네", "1번" 같은 짧은 말도 답으로 받는다
function expectsAnswer(lastAssistant) {
  return hasOptions(lastAssistant) || /[?？]\s*$/.test(speakable(lastAssistant).trim());
}

// 인식 후보 여러 개 중 문맥에 맞는 것 고르기: 번호 선택지가 있었으면 "N번"으로 들린 후보를 우선
function pickAlternative(alts, lastAssistant) {
  alts = (alts || []).map(a => (a || "").trim()).filter(Boolean);
  if (!alts.length) return "";
  if (hasOptions(lastAssistant)) { const hit = alts.find(a => /([일이삼사오육칠팔구십]|\d)\s*번/.test(a)); if (hit) return hit; }
  return alts[0];
}

// 물음표: 음성 인식은 억양을 안 알려 주므로 말끝과 의문사로 판단한다
const Q_END = /(습니까|[가-힣]까|까요|나요|가요\?|인가|는가|던가|건가|냐|어때|어떄|맞죠|맞지|그치|그렇지|줄래|줄래요|되나|되니|있니|없니|했니|됐니|거니|아닌가|는지|은지|인지|을지|할지)$/;
const Q_WORD = /(뭐(?!든)|뭘|뭔|무엇(?!이든)|무슨|어디(?!든|나)|언제(?!나|든)|누가|누구(?!나|든)|왜(?!냐)|어떻게(?!든)|어떤|어느|얼마|몇)/;
const Q_WEAK = /(어|야|지|죠|요|해|돼|나|데|니|래|대)$/;
const NOT_Q = /(줘|줘요|주세요|해라|하자|해봐|봐요|하세요|할게|할게요|니다|그러니까|으니까|니까|아까|아니)$/;

function addQuestionMark(t) {
  if (!t || /[.!?。…？]$/.test(t)) return t;
  if (NOT_Q.test(t)) return t;
  if (Q_END.test(t)) return t + "?";
  if (Q_WORD.test(t) && Q_WEAK.test(t)) return t + "?";
  return t;
}

function fixSpeech(text, lastAssistant) {
  let t = (text || "").replace(/\s+/g, " ").trim();
  if (!t) return t;
  const opts = optionNumbers(lastAssistant), short = t.length <= 8;
  // 문장 맨 앞에서 또렷하게 번호를 말한 경우("일번", "삼번으로 해줘") → "1번". '이번'은 '이번에'와 헷갈리므로 선택지 2가 있었고 짧게 말했을 때만.
  t = t.replace(new RegExp(`^([일이삼사오육칠팔구십])\\s*번${NSUF}(?=[\\s.!?]|$)`), (m, n, s) =>
    (n === "이" && !(opts.has(2) && short)) ? m : `${KNUM[n]}번${s || ""}`);
  if (opts.size) {
    // 선택지를 준 직후의 "일본/이본/삼범…" 은 번호를 잘못 들은 것(실제로 있던 번호일 때만 고친다)
    t = t.replace(new RegExp(`(^|\\s)([일이삼사오육칠팔구십])\\s*(본|뻔|범|봉|번)${NSUF}(?=[\\s.!?]|$)`, "g"), (m, p, n, w, s) =>
      (!opts.has(KNUM[n]) || (n === "이" && w === "번" && !short)) ? m : `${p}${KNUM[n]}번${s || ""}`);
    t = t.replace(/(^|\s)(\d{1,2})\s*(본|뻔|범|봉)(?=[\s.!?]|$|이|으|요|을|로)/g, (m, p, n) => opts.has(+n) ? `${p}${n}번` : m);
    if (/^\d{1,2}$/.test(t) && opts.has(+t)) t += "번";       // 숫자만 말한 경우
  }
  return addQuestionMark(t);
}

// 소리로 읽을 부분만: '---' 아래(화면 전용), 코드, 도구 줄, 링크, 마크다운 기호는 뺀다
function speakable(text) {
  let t = (text || "").split(/\n\s*-{3,}\s*(?:\n|$)/)[0];
  return t.replace(/```[\s\S]*?(```|$)/g, " ").replace(/^.*🔧.*$/gm, " ").replace(/\[첨부 이미지:[^\]]*\]/g, " ")
    .replace(/`([^`]*)`/g, "$1").replace(/\[([^\]]*)\]\([^)]*\)/g, "$1").replace(/https?:\/\/\S+/g, " 링크 ")
    .replace(/[A-Za-z]:\\[^\s]+|(?:\/[\w.\-]+){3,}/g, " 해당 경로 ")
    .replace(/#(\d+)/g, "$1번").replace(/\*+|~~+|__+/g, "").replace(/[#>|]+/g, " ").replace(/^\s*[-•]\s+/gm, "").replace(/^(\s*)(\d{1,2})[.)]\s+/gm, "$1$2번, ").replace(/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}]/gu, " ").replace(/[ \t]+/g, " ");
}

// 스트리밍 중 이미 읽은 위치(pos) 뒤에서 '끝난 문장'까지만 잘라 준다. done 이면 나머지 전부.
function nextSpeech(text, pos, done) {
  const rest = speakable(text).slice(pos);
  if (done) return rest;
  const m = rest.match(/^[\s\S]*?[.!?。…](?=\s)|^[\s\S]*?\n/);
  if (!m) return "";
  let out = m[0], more;
  while ((more = rest.slice(out.length).match(/^[\s\S]*?[.!?。…](?=\s)|^[\s\S]*?\n/))) out += more[0];
  return out;
}

// 스피커로 나온 Jarvis 자신의 목소리를 마이크가 다시 주워 들은 것인지(방금 읽은 문장과 거의 같은 말)
function isEcho(heard, spoken) {
  const n = x => (x || "").replace(/[^0-9A-Za-z가-힣]/g, "");
  const h = n(heard), s = n(spoken);
  if (h.length < 5 || !s) return false;   // "네", "1번", "허용" 같은 짧은 답은 방금 읽은 문장에 있던 말이어도 사용자의 답으로 본다
  if (s.includes(h)) return true;
  if (h.length < 6) return false;
  let hit = 0; for (let i = 0; i < h.length - 1; i++) if (s.includes(h.slice(i, i + 2))) hit++;
  return hit / (h.length - 1) >= 0.75;
}

if (typeof module !== "undefined") module.exports = { fixSpeech, addQuestionMark, hasOptions, optionNumbers, expectsAnswer, pickAlternative, speakable, nextSpeech, isEcho };
