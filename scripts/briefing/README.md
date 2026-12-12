# 일일 항공 브리핑 스크립트

| 파일 | 역할 |
|---|---|
| `collect_weather.py` | 기상청 API허브(METAR/TAF/SIGMET) + NOAA + JTWC 수집, 상태 판정, 기상 보드 HTML·요약 JSON 생성 |
| `collect_news.py` | 뉴스 후보 수집·검증: 구글뉴스(국내·영문) + 해외 매체 RSS, 원문 보도일시 확인, 중복 묶음, 잡음 제거 → `news.json` |
| `resolve_links.py` | Google News 중계 링크를 언론사 원문 URL로 변환(collect_news.py 도 사용) |
| `assemble.py` | brief.json + weather.json → 메일 HTML (뉴스 → 기상 순서). 결과는 손으로 고치지 않는다 |
| `common.py` | 카드/타임라인/배지 렌더링 헬퍼 (배경색은 Gmail 호환을 위해 `background-color`) |
| `brief.example.json` | 모델이 작성하는 brief.json 예시 (`window`: 수집 기간, `test`: 테스트 표기) |

```
python3 collect_weather.py /tmp/weather.json
python3 collect_news.py --since 2026-12-11T06:35+09:00 /tmp/news.json   # --since 생략 시 직전 평일 같은 시각부터, 최대 72시간
python3 assemble.py /tmp/brief.json /tmp/weather.json /tmp/mail.html
```

환경변수 `KMA_SERVICE_KEY` 필요(기상청 API허브 authKey). 키는 저장소에 넣지 않는다.
전체 절차는 저장소 루트의 `daily-briefing-prompt.md` 참고.
