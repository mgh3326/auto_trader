# KR 시장 온도 비교 (hk 8611, 측정 hk 8621)

2026-12-07·08 세션을 pi 정착 봉으로 재계산했다. Auto Trader는
`44beef1ab`의 `build_snapshot` 드라이런과 같은 입력 조회·정착 판정·산식을 사용했다.
Quantus 수치는 [시장 온도 페이지](https://www.quantus.kr/signal/temp?mkt=KR)의
`historyV2.KR`에서 다시 확인했다. 로컬 추출본 경로는 이 호스트에 없어 공개 페이지를 사용했다.

## 실측 비교

비율은 %, RSI 순과열과 비율 차이는 %p, 합성은 °다. 차이는 Auto Trader − Quantus이며
반올림 전 Auto Trader 값과 Quantus 시계열의 소수점 한 자리 값을 사용했다.
Quantus 화면의 합성 정수는 각각 40°와 47°다. 원인 분류에는 미확인 후보를 명시했다.

| 세션 | 지표 | Auto Trader | Quantus | 차이 | 원인 분류 |
| --- | --- | ---: | ---: | ---: | --- |
| 2026-12-07 | 200일선 초과 | 15.33 | 17.0 | -1.67 | 유니버스·평가 가능 이력, 차이의 기여도 미확인 |
| 2026-12-07 | 20일선 초과 | 65.50 | 62.7 | +2.80 | 유니버스·평가 가능 이력, 차이의 기여도 미확인 |
| 2026-12-07 | 당일 상승 | 53.92 | 52.5 | +1.42 | 유니버스·산식, Quantus 합성용 상승 비율의 세부 기준 미확인 |
| 2026-12-07 | 52주 고점 5% 이내 | 1.36 | 5.1 | -3.74 | 유니버스·산식, 고점 입력과 이력 결손 처리의 기여도 미확인 |
| 2026-12-07 | RSI 순과열 | 2.54 | 3.3 | -0.76 | 유니버스·산식, RSI 임계값 경계와 이력의 기여도 미확인 |
| 2026-12-07 | 합성 | 37.73 | 40.4 | -2.67 | 구성 입력 차이 + 합성 산식 |
| 2026-12-08 | 200일선 초과 | 17.70 | 18.6 | -0.90 | 유니버스·평가 가능 이력, 차이의 기여도 미확인 |
| 2026-12-08 | 20일선 초과 | 77.41 | 72.4 | +5.01 | 유니버스·평가 가능 이력, 차이의 기여도 미확인 |
| 2026-12-08 | 당일 상승 | 74.91 | 77.8 | -2.89 | 유니버스·산식, Quantus 합성용 상승 비율의 세부 기준 미확인 |
| 2026-12-08 | 52주 고점 5% 이내 | 1.27 | 4.9 | -3.63 | 유니버스·산식, 고점 입력과 이력 결손 처리의 기여도 미확인 |
| 2026-12-08 | RSI 순과열 | 4.33 | 4.4 | -0.07 | 유니버스·산식, RSI 임계값 경계와 이력의 기여도 미확인 |
| 2026-12-08 | 합성 | 45.12 | 46.9 | -1.78 | 구성 입력 차이 + 합성 산식 |

## 유니버스와 정착 기준

조회 시점 활성 `STOCK` 2,728종목(KOSPI 911, KOSDAQ 1,817)이다.
활성 ETF 1,199, REIT 22, 외국주식 12, 예탁증서 10, 인프라펀드 2는 제외했다.
이 유니버스는 조회일 기준이며 당시 상장폐지 이력을 복원하지 않는다. Quantus 공개 페이지에서
두 날짜의 종목 명단, 자산 유형과 구성별 분모를 확인할 수 없어 교집합의 크기와 유니버스 단독 효과는 미확인이다.

| 세션 | 입력 관측 시각 (UTC) | SQL 행 | 정착 대상일 봉 (종목) | 공식 OHLC 조건 충족 (종목) |
| --- | --- | ---: | ---: | ---: |
| 2026-12-07 | 2026-12-09 06:44:53.752889+00:00 | 669,757 | 2,728 | 2,617 |
| 2026-12-08 | 2026-12-09 06:45:19.107089+00:00 | 669,852 | 2,726 | 2,615 |

공식 OHLC가 모두 양수이고 같은 종목·시장·세션의 저장 시가와 공식 시가가 일치하면 공식 고가·종가를 사용했다.
동일 SQL 결과의 전 이력에 저장 고가·종가만 사용해 다시 계산했다. 두 날 모두 여섯 값의 차이는 0이었다.
아래 차이는 공식 우선 − 저장 봉 전용이다.
이 대조는 pi 내부 가격 선택의 영향이며 Quantus의 원천 종가·수정주가 기준은 공개 자료에서 확인되지 않았다.

| 세션 | 지표 | 평가 | 대상일 봉 없음 | 정착 조건 미충족 | 이력 부족 | 저장 봉 전용 | 공식 우선 − 저장 봉 전용 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 2026-12-07 | 200일선 초과 | 2,068 | 0 | 588 | 72 | 15.33 | +0.00 |
| 2026-12-07 | 20일선 초과 | 2,119 | 0 | 600 | 9 | 65.50 | +0.00 |
| 2026-12-07 | 당일 상승 | 2,728 | 0 | 0 | 0 | 53.92 | +0.00 |
| 2026-12-07 | 52주 고점 5% 이내 | 2,054 | 0 | 580 | 94 | 1.36 | +0.00 |
| 2026-12-07 | RSI 순과열 | 2,123 | 0 | 600 | 5 | 2.54 | +0.00 |
| 2026-12-07 | 합성 | — | — | — | — | 37.73 | +0.00 |
| 2026-12-08 | 200일선 초과 | 2,068 | 2 | 586 | 72 | 17.70 | +0.00 |
| 2026-12-08 | 20일선 초과 | 2,120 | 2 | 598 | 8 | 77.41 | +0.00 |
| 2026-12-08 | 당일 상승 | 2,726 | 2 | 0 | 0 | 74.91 | +0.00 |
| 2026-12-08 | 52주 고점 5% 이내 | 2,055 | 2 | 578 | 93 | 1.27 | +0.00 |
| 2026-12-08 | RSI 순과열 | 2,124 | 2 | 598 | 4 | 4.33 | +0.00 |
| 2026-12-08 | 합성 | — | — | — | — | 45.12 | +0.00 |

장·단기는 현재 종가를 포함한 정규 세션 200·20개를 연속해서 비교한다. 상승은 직전 정규
세션 종가보다 큰 경우이며, Quantus는 합성용 상승 비율이 시장 상승 비율과 다를 수 있다고
명시한다. 고점은 최근 52주 정규 세션 일중 고가의 최대치다. Quantus의 고점 원천과 결손 처리
규칙은 미확인이다. RSI는 연속 정착 종가 최대 250개를 쓰는 Wilder RSI(14)다. v1은
`>=70`과 `<=30`을 쓰며 Quantus 방법론은 `>70`과 `<30`을 쓴다. 경계값과
평활화의 효과는 분리하지 못했다. v1 계약을 어긴 산식은 확인되지 않아 코드 변경은 없다.

## 합성 차이

v1은 네 비율과 `50 + RSI 순과열`의 동일가중 평균이다.

| 세션 | Quantus 입력에 v1 적용 | Auto Trader − 동일 산식 Quantus | 동일 산식 Quantus − 공개 합성 |
| --- | ---: | ---: | ---: |
| 2026-12-07 | 38.12 | -0.39 | -2.28 |
| 2026-12-08 | 45.62 | -0.50 | -1.28 |

공개 방법론의 가중치는 지표 순서대로 30/20/15/15/20%다. 같은 RSI 이동값을 쓰고
공개 구성값에 이 가중치를 직접 곱하면 36.940°와 43.345°가 나온다. 공개 합성보다
각각 3.460°와 3.555° 낮으므로 반올림만으로 설명되지 않는다. Quantus 내부 정규화와
합성 입력은 확인되지 않았다.

공개 시계열의 값을 정확한 관측값으로 두고, 위 다섯 입력의 비음수 선형 가중치 합이 1이라고
가정하면 두 날짜의 합성은 가중치를 유일하게 정하지 못한다. 각 관측의 내적과 가중치 합을
등식으로 두고, 세 변수씩 골라 나머지를 0으로 둔 연립방정식의 비음수 꼭짓점을 열거했다.
지표별 최소–최대는 0–47.83%, 0–58.28%, 3.65–23.73%, 0–38.07%, 0–49.90%다.
각 구간의 끝점은 서로 다른 해에서 나올 수 있으며 관측값 반올림과 비선형 변환은 이 모형에
포함하지 않았다.

## 재현

유니버스 분포는 다음 SELECT로 읽었다.

```sql
SELECT exchange, security_type, count(*)
FROM public.kr_symbol_universe
WHERE is_active
GROUP BY 1, 2
ORDER BY 1, 2;
```

아래 코드를 임시 파일에 저장하고 저장소 루트에서
`PYTHONPATH=. uv run --locked python /tmp/athk8621-compare.py`로 실행한다.
`_INPUTS`에서 저장 가격과 오버레이 여부를 추가로 읽고 두 계산에 같은 조회 결과를 재사용한다.
날짜별 KST 조회 시작은 `2025-11-28 00:00:00+09:00`와 `2025-12-01 00:00:00+09:00`다.
운영 DB의 현재 입력을 읽으므로 조회 시점에 따라 값과 커버리지가 달라질 수 있다.

```python
import asyncio
import csv
import io
import json
import subprocess
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.services import kr_market_temperature as mt


class ReadOnlyPi:
    async def execute(self, statement, params):
        sql = str(statement)
        sql = sql.replace(
            "AS high\n",
            "AS high, c.close AS stored_close, c.high AS stored_high, "
            "o.symbol AS overlay_symbol\n",
        )
        for name, value in params.items():
            literal_type = "date" if name == "session_date" else "timestamptz"
            sql = sql.replace(f":{name}", f"{literal_type} '{value.isoformat()}'")
        psql = (
            "sudo -n docker exec -i -u postgres at-pg psql -X -q --csv "
            "-p 25432 -d auto_trader -v ON_ERROR_STOP=1 "
            "-c 'SET default_transaction_read_only = on' -f -"
        )
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "pi", psql],
            input=sql + ";\n",
            text=True,
            capture_output=True,
            check=True,
        )
        rows = []
        for row in csv.DictReader(io.StringIO(result.stdout)):
            for name in ("time", "ingested_at", "first_received_at", "input_basis_at"):
                row[name] = mt.datetime.fromisoformat(row[name]) if row[name] else None
            for name in ("close", "high", "stored_close", "stored_high"):
                row[name] = Decimal(row[name]) if row[name] else None
            rows.append(SimpleNamespace(**row))
        return rows


async def main():
    for day in (date(2026, 12, 7), date(2026, 12, 8)):
        db = ReadOnlyPi()
        original = db.execute

        async def load(statement, params, original=original):
            nonlocal rows, scanned_from
            if rows is None:
                rows = await original(statement, params)
                scanned_from = params["start"]
            return rows

        rows = None
        scanned_from = None
        db.execute = load
        snapshot = await mt.build_snapshot(db, day, backfilled=day.day == 7)
        summary = {}
        for row in rows:
            if row.time is None or row.time.astimezone(mt.KST).date() != day:
                continue
            settled = row.ingested_at.astimezone(mt.KST).date() > day
            settled = (
                settled
                and max(row.ingested_at, row.first_received_at or row.ingested_at)
                <= row.input_basis_at
            )
            if settled:
                summary[row.symbol] = bool(row.overlay_symbol)
        for row in rows:
            row.close, row.high = row.stored_close, row.stored_high
        stored = await mt.build_snapshot(db, day, backfilled=day.day == 7)
        print(
            json.dumps(
                {
                    "day": day,
                    "scan_start": scanned_from,
                    "rows": len(rows),
                    "target_settled": len(summary),
                    "target_overlay": sum(summary.values()),
                    "merged": snapshot,
                    "stored_only": stored,
                },
                default=str,
            ),
            flush=True,
        )


asyncio.run(main())
```
