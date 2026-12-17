// node tests/voice_test.js — 음성 보정/읽기 로직 검사 (pytest 의 test_voice_js 가 실행)
const assert = require("assert");
const v = require("../jarvis/web/voice.js");
const OPT = "어떻게 할까요?\n1. 지금 바로 수정\n2. 계획만 먼저\n3. 취소";
const eq = (a, b) => assert.strictEqual(a, b);

// 번호 답을 '일본' 등으로 잘못 들은 경우
eq(v.fixSpeech("일본", OPT), "1번");
eq(v.fixSpeech("일본으로 해줘", OPT), "1번으로 해줘");
eq(v.fixSpeech("일번", ""), "1번");
eq(v.fixSpeech("삼번이요", OPT), "3번이요");
eq(v.fixSpeech("이번", OPT), "2번");
eq(v.fixSpeech("그럼 이본", OPT), "그럼 2번");
eq(v.fixSpeech("2", OPT), "2번");
eq(v.fixSpeech("1본", OPT), "1번");
// 고치면 안 되는 말
eq(v.fixSpeech("일본 여행 계획 짜줘", ""), "일본 여행 계획 짜줘");
eq(v.fixSpeech("일본어 번역해줘", OPT), "일본어 번역해줘");
eq(v.fixSpeech("이번에 수정한 거 보여줘", OPT), "이번에 수정한 거 보여줘");
eq(v.fixSpeech("이번 주 일정 알려줘", OPT), "이번 주 일정 알려줘");
eq(v.fixSpeech("사본 만들어줘", OPT), "사본 만들어줘");          // 4번 선택지는 없었음
eq(v.fixSpeech("이번", ""), "이번");

// 물음표
eq(v.fixSpeech("이거 왜 안 돼", ""), "이거 왜 안 돼?");
eq(v.fixSpeech("지금 뭐 하고 있어", ""), "지금 뭐 하고 있어?");
eq(v.fixSpeech("작업 다 끝났나요", ""), "작업 다 끝났나요?");
eq(v.fixSpeech("이렇게 하면 될까", ""), "이렇게 하면 될까?");
eq(v.fixSpeech("그 파일 어디 있는데", ""), "그 파일 어디 있는데?");
eq(v.fixSpeech("이게 맞는 건가", ""), "이게 맞는 건가?");
eq(v.fixSpeech("오늘 날씨 어때", ""), "오늘 날씨 어때?");
eq(v.fixSpeech("이미 물어봤어?", ""), "이미 물어봤어?");
// 질문이 아닌 말
eq(v.fixSpeech("로그 저장 기능 추가해줘", ""), "로그 저장 기능 추가해줘");
eq(v.fixSpeech("뭐가 문제인지 알려줘", ""), "뭐가 문제인지 알려줘");
eq(v.fixSpeech("아까 말했으니까", ""), "아까 말했으니까");
eq(v.fixSpeech("언제나 그렇게 해", ""), "언제나 그렇게 해");
eq(v.fixSpeech("왜냐하면 그게 더 빨라", ""), "왜냐하면 그게 더 빨라");
eq(v.fixSpeech("  띄어쓰기   정리  ", ""), "띄어쓰기 정리");

// 후보 중 문맥에 맞는 것 고르기
eq(v.pickAlternative(["일본", "일번", "1번"], OPT), "일번");
eq(v.pickAlternative(["일본", "일번"], "무엇을 도와드릴까요?"), "일본");
assert.ok(v.expectsAnswer(OPT)); assert.ok(v.expectsAnswer("바로 진행할까요?")); assert.ok(!v.expectsAnswer("끝났어요."));
assert.ok(v.expectsAnswer("진행할까요?\n\n---\n자세한 내용은 아래"));

// 소리로 읽을 부분
const R = "네, 고쳤어요. **테스트**도 통과했어요.\n`🔧 Bash: pytest`\n\n---\n자세한 내용\n```py\nprint(1)\n```";
const sp = v.speakable(R);
assert.ok(!sp.includes("자세한") && !sp.includes("🔧") && !sp.includes("*") && sp.includes("테스트도 통과했어요"));
assert.ok(!v.speakable("파일은 C:\\Users\\me\\a.txt 에 있어요").includes("Users"));
eq(v.speakable("1. 지금 바로 수정\n2. 계획만 먼저").trim(), "1번, 지금 바로 수정\n2번, 계획만 먼저");
// 스트리밍: 끝난 문장만 읽고, 이어서 나머지를 읽는다
let pos = 0, said = "";
for (const part of ["네, 고쳤", "네, 고쳤어요. 테스", "네, 고쳤어요. 테스트도 통과했어요.\n\n---\n화면 전용"]) {
  const n = v.nextSpeech(part, pos, false); pos += n.length; said += n;
}
said += v.nextSpeech("네, 고쳤어요. 테스트도 통과했어요.\n\n---\n화면 전용", pos, true);
eq(said.replace(/\s+/g, " ").trim(), "네, 고쳤어요. 테스트도 통과했어요.");
eq(v.nextSpeech("버전은 1.2", 0, false), "");                     // 소수점에서 끊지 않는다
// 스피커 소리를 마이크가 다시 들은 경우
assert.ok(v.isEcho("고쳤어요 테스트도", "네, 고쳤어요. 테스트도 통과했어요."));
assert.ok(v.isEcho("네 고쳤어요 테스트도 통과했어", "네, 고쳤어요. 테스트도 통과했어요."));
assert.ok(!v.isEcho("그럼 병합해 줘", "네, 고쳤어요. 테스트도 통과했어요."));
assert.ok(!v.isEcho("네", ""));
assert.ok(!v.isEcho("허용", "승인이 필요한 작업이 있어요. 화면을 보고 허용 또는 거부라고 말해 주세요."));
assert.ok(!v.isEcho("1번", "네, 1번으로 할까요?"));
assert.ok(v.isEcho("허용 또는 거부라고", "승인이 필요한 작업이 있어요. 화면을 보고 허용 또는 거부라고 말해 주세요."));
console.log("voice ok");
