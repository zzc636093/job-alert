# 채용 알리미

금융투자협회 · 사람인 · 잡코리아 · 잡플래닛에서 **내 키워드 공고만** 모아
폰 앱(웹앱) 하나로 보고, 새 공고는 **텔레그램 알림**으로 받는 개인용 프로그램입니다.

```
GitHub Actions (하루 9번 자동 실행, 무료)
   └─ scraper/collect.py ── 4개 사이트 수집 → 키워드/제외어 필터 → 중복 제거
          ├─ docs/data/jobs.json 저장 ──▶ GitHub Pages 웹앱 (폰 홈 화면에 추가)
          └─ 새 공고만 ──▶ 텔레그램 봇 푸시 알림
```

컴퓨터를 켜둘 필요 없고, 서버 비용도 0원입니다.

---

## 설치 (처음 한 번, 약 15분)

### 1. GitHub 저장소 만들기
1. github.com 로그인 → 우측 상단 **+ → New repository**
2. 이름: `job-alert` / **Public** 선택 → Create
   - 무료 계정은 Public 저장소만 GitHub Pages(앱 화면)를 쓸 수 있어요. 공고 목록과 키워드가 공개된다는 점만 참고하세요.
3. **uploading an existing file** 링크 → 이 폴더 안의 파일·폴더를 **전부** 끌어다 놓고 Commit
   - `.github` 폴더는 숨김 폴더라 맥 Finder에서 안 보일 수 있어요. Finder에서 `Cmd + Shift + .` 을 누르면 보입니다.

### 2. 텔레그램 봇 만들기 (알림용)
1. 텔레그램에서 **@BotFather** 검색 → `/newbot` → 이름/아이디 입력 → **토큰**(`123456:ABC...`)을 복사
2. 방금 만든 봇과 대화방을 열고 아무 메시지(`안녕`)나 보내기
3. 브라우저에서 `https://api.telegram.org/bot<토큰>/getUpdates` 열기 → `"chat":{"id": 숫자` 의 **숫자**가 Chat ID

### 3. 저장소에 비밀값 넣기
저장소 **Settings → Secrets and variables → Actions → New repository secret**
| Name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | 2-1에서 받은 토큰 |
| `TELEGRAM_CHAT_ID` | 2-3에서 찾은 숫자 |

### 4. 앱 화면 켜기 (GitHub Pages)
**Settings → Pages** → Source: *Deploy from a branch* → Branch: `main`, 폴더: `/docs` → Save
→ 1~2분 뒤 `https://<내아이디>.github.io/job-alert/` 주소가 생깁니다.

### 5. 첫 수집 실행
**Actions** 탭 → (처음이면 "I understand… enable" 버튼) → **채용공고 수집 → Run workflow**
→ 1~2분 뒤 텔레그램으로 "연결 완료" 메시지가 옵니다.

### 6. 폰 홈 화면에 추가
- **아이폰**: Safari로 앱 주소 열기 → 공유 버튼 → **홈 화면에 추가**
- **안드로이드**: Chrome으로 열기 → ⋮ 메뉴 → **홈 화면에 추가 / 앱 설치**

---

## 사용법

- **키워드 바꾸기**: 저장소에서 `config.yml` → 연필(✏️) → 수정 → Commit. 폰 GitHub 앱/웹에서도 됩니다. 저장하면 바로 다시 수집해요.
- **노이즈 공고 거르기**: `exclude`에 단어 추가 (예: 트레이더 검색에 섞이는 '이마트 트레이더스')
- **앱 화면**
  - `새 공고` 탭: 마지막으로 앱을 본 뒤 새로 발견된 공고 (NEW 표시)
  - 사이트/키워드 칩으로 필터, 상단 검색창으로 회사명·제목 검색
  - ☆ 저장 → `저장함` 탭에 모임 / ✕ 숨기기 (되돌리기 가능)
  - 저장·숨김은 그 폰에만 기록됩니다
- **수집 시간**: 한국시간 07~23시 사이 2시간마다. 바꾸려면 `.github/workflows/collect.yml`의 `cron` (UTC 기준) 수정

## 내 컴퓨터에서 직접 돌려보기
```bash
pip install -r requirements.txt
python scraper/collect.py --dry-run   # 저장·알림 없이 결과만 출력
python tests/test_parsers.py          # 파서 테스트
```

## 문제가 생기면
- 앱 상단에 "⚠️ ○○ 수집 실패"가 보이면 그 사이트가 일시적으로 막았거나 화면 구조가 바뀐 것입니다.
  Actions 탭의 실행 로그에 원인이 나와요. 사이트 구조가 바뀌면 `scraper/collect.py`의 해당 `parse_…` 함수만 고치면 됩니다.
- GitHub Actions는 해외(미국) 서버에서 돌아서, 드물게 국내 사이트가 해외 접속을 막을 수 있어요. 그럴 땐 맥에서 직접 실행하도록 바꿀 수 있습니다.
- 개인 용도로 하루 몇 번만 조회하도록 되어 있어요. 수집 빈도를 과하게 올리지 마세요(사이트 이용약관·차단 위험).
- 공고는 처음 발견 후 60일이 지나면 목록에서 정리됩니다 (`keep_days`).
