# steamfriends-voice-bot

디스코드 서버의 음성방 체류시간을 회원별로 집계하는 봇이다. 매달 상위 10명을 발표하고, CSV와 월별 합계 API를 제공한다. 서버 밖 친구를 부르는 외부인방도 만든다.

## 기능

- **음성 통계:** 회원별 음성방 체류시간을 월(한국 시간) 단위로 합산한다. AFK와 제외한 방은 빼고 모두 센다.
- **월간 발표:** 매월 1일 09:00에 지난달 상위 10명을 정한 채널에 올린다. 놓친 달은 최대 3개월까지 올린다.
- **외부인방:** 초대방에 들어가면 새 음성방과 24시간짜리 초대 링크를 만든다. 모두 나가면 방과 링크가 사라진다.
- **API:** `GET /api/v1/voice-stats?month=YYYY-MM`(Bearer 키), `GET /healthz`.
- **사이트 인증(선택):** 외부 사이트가 발급한 코드를 확인하고 역할을 준다. 설정이 없으면 꺼져 있다.

명령어는 `/음성통계`, `/외부인방`이고, 인증을 켜면 `/인증`이 추가된다.

## 설치

1. [디스코드 개발자 포털](https://discord.com/developers/applications)에서 봇을 만들고 `bot`, `applications.commands` 범위로 서버에 초대한다.
2. 설정 파일을 만들고 실행한다. 데이터는 `data/voice.db`에 저장된다. 이 폴더는 컨테이너 사용자(UID 10001)가 쓸 수 있어야 한다.

```
cp bot.env.example bot.env
mkdir -p data && sudo chown 10001 data
docker compose up -d --build bot
```

3. `/음성통계 발표채널`로 발표할 채널을 정한다. 외부인방을 쓰려면 봇 역할에 "채널 관리"와 "멤버 이동" 권한을 주고 `/외부인방 설치`를 실행한다.

API를 외부에 열려면 `tunnel.env`에 Cloudflare 터널의 `TUNNEL_TOKEN`을 넣고 `tunnel` 서비스도 실행한다.

## 코드 구조

| 파일 | 역할 |
|---|---|
| `bot/tracker.py` | 음성 상태를 구간으로 저장하고 관찰 구간을 관리 |
| `bot/stats.py` | 월 합계, 누락 구간, 수집 범위 판정 |
| `bot/announcer.py` | 월간 발표 |
| `bot/report.py`, `bot/api.py` | CSV, 순위 문구, API |
| `bot/guestroom.py` | 외부인방 |
| `bot/verify.py` | 사이트 인증 |
| `bot/store.py` | SQLite 스키마와 쿼리 |
| `bot/main.py` | 디스코드 이벤트, 슬래시 명령, 주기 작업 |

### 집계 원칙

- 봇이 서버를 실제로 보고 있던 시간만 관찰로 기록한다. 끊긴 시간은 추측해서 채우지 않고 누락으로 남긴다.
- 한 달 누락이 60분 이하이면 `complete`로 판정한다.
- 프로세스가 멈췄거나 시스템 시계가 튀면 그 사이를 누락으로 처리한다.
- 월간 발표는 달마다 한 번만 남는다. 같은 달 글이 둘이면 오래된 것만 남긴다.

## 알려진 한계

- 네트워크가 조용히 끊기면 알아챌 때까지 1~2분이 관찰로 기록될 수 있다.
- 봇이 볼 수 없는 음성방은 집계되지 않는다.
- 외부인방 링크로 들어온 사람은 서버 멤버가 된다. 임시 멤버 초대라서 역할이 없으면 접속을 끊을 때 자동으로 나가지지만, 다른 봇이 역할을 붙이면 남는다.

## 테스트

```
pip install -r requirements.txt pytest pytest-asyncio pytest-aiohttp
python -m pytest -q
```

## 라이선스

[MIT](LICENSE)
