# KR case retro — 2026-12-01 (hk 7995)

Read-only retro of three KR cases from stored data. No app behaviour changed. Times are KST.
`known` always means **first receipt by us** (`first_received_at` / `retrieved_at` / `stored_at`), never the event or
provider time. "Unknown" always names the source that would answer it.

## How to regenerate

```bash
# DATABASE_URL must name a reader; every query runs in one REPEATABLE READ READ ONLY transaction
uv run python -m scripts.kr_case_retro --date 2026-12-01 --symbols 105560,034020,000660
#   --format json     the same rows as JSON
#   --book-tape-dir D fillwire NXT book tape root; without it every replay fill is `undeterminable`
#   --no-replay       skip the hk 7589 session replay summary
```

The tables below are the script output for this date, one block per symbol, pasted verbatim (the `## <symbol>` heading
line is the only thing replaced). The data was read from the production AT database through a read-only session on
2026-12-02 08:00–09:00 KST; rows that arrive or are corrected later (for example the official KRX daily bar,
`unrevised_auction_bar` below) may differ on a rerun. `tests/scripts/test_kr_case_retro.py` pins the table headers and
the read-only guarantees (SELECT-only query set, `READ ONLY` transaction first, no order/broker imports).

## Shared context

#### KR scoring runs of the window (all symbols)
| cutoff (KST) | venue | session | policy | min readiness | buy rows | sell rows |
|---|---|---|---|---|---|---|
| 11-30 15:54:49 | KRX | post_regular | v1 | none stored | 200 | 33 |
| 11-30 16:55:54 | KRX | post_regular | v3 | 0.5 | 200 | 33 |
| 12-01 07:52:50 | KRX | pre_regular | v4 | 0.5 | 200 | 32 |
| 12-01 13:26:30 | KRX | regular | v4 | 0.5 | 200 | 32 |
| 12-01 14:34:35 | KRX | regular | v4 | 0.5 | 200 | 32 |

#### Session-minutes runs 07:55-09:40 KST (distinct symbols stored per run)
| run (batch suffix) | first receipt (KST) | symbols stored |
|---|---|---|
| 20261130T230149Z-b9816065 | 08:01:51 | 43 |
| 20261130T230619Z-99585718 | 08:06:19 | 43 |
| 20261130T231122Z-97a090b0 | 08:11:23 | 43 |
| 20261130T231619Z-2e98a230 | 08:16:20 | 43 |
| 20261130T232144Z-007f6a59 | 08:21:46 | 43 |
| 20261130T232544Z-5487ca89 | 08:25:45 | 43 |
| 20261130T233638Z-9faf08dd | 08:36:40 | 43 |
| 20261130T234354Z-1ed6855f | 08:43:55 | 43 |
| 20261130T234626Z-4bb5cd75 | 08:46:26 | 43 |
| 20261130T235051Z-ffa24b80 | 08:50:52 | 43 |
| 20261130T235539Z-1edb0cf7 | 08:55:39 | 43 |
| 20261201T001028Z-468978f5 | 09:10:29 | 150 |
| 20261201T001701Z-48fcb6bf | 09:17:01 | 150 |
| 20261201T002114Z-376537c8 | 09:21:15 | 150 |
| 20261201T002549Z-3cf37650 | 09:25:53 | 150 |
| 20261201T003222Z-53b381b7 | 09:32:22 | 150 |

#### KR disclosures carrying an impact_hint (month to date)
| source | disclosures | with impact_hint |
|---|---|---|
| dart | 513 | 0 |
| naver_disclosure | 37 | 0 |

What the shared tables say:

- KR scoring ran five times in the window. Policy v1 (11-30 15:54) stored no factor detail and no minimum readiness;
  v3/v4 require readiness ≥ 0.5 to be ranked.
- Before the 09:10 run the session-minutes collector stored **43 symbols per run**; from the 09:10 run it stored **150**
  (the run cap). There is no run stored at 09:00 or 09:05: unknown why (missing source: Dagu run history).
- No KR level-plan batch exists in the database at all (only `us` and `upbit`, first batch 12-01 23:19), so no KR plan
  existed for any case. Why: unknown (missing source: Dagu run history / registration state of `at-level-plans`).
- No stored KR disclosure carries `impact_hint`; nothing in the repo writes it for KR disclosures.

## Case 1 — KB금융 105560 (collection slot / budget cut)

<!-- generated:timeline 105560 -->
| known (KST) | source | what |
|---|---|---|
| 11-30 07:20:54 | screener_pick_log | screen_stocks_live/screen_stocks admitted (returned_to_session) rank 8 |
| 11-30 14:35:52 | screener_pick_log | screen_stocks_live/screen_stocks admitted (returned_to_session) rank 2 |
| 11-30 15:54:49 | candidate_scoring_runs | buy board rank 1 (cutoff 15:54:49) |
| 11-30 16:55:54 | candidate_scoring_runs | buy board rank 1 (cutoff 16:55:54) |
| 12-01 07:21:26 | screener_pick_log | screen_stocks_live/screen_stocks admitted (returned_to_session) rank 1 |
| 12-01 07:52:50 | candidate_scoring_runs | buy board rank 1 (cutoff 07:52:50) |
| 12-01 09:02:24 | intraday movers | first capture priceTop, best rank 7, 74 snapshots |
| 12-01 09:11:07 | session minutes | first stored KRX bars received (earliest bar 09:00:00, batch ...20261201T001028Z-468978f5) |
| 12-01 09:11:09 | session minutes | first stored NTX bars received (earliest bar 08:13:00, batch ...20261201T001028Z-468978f5) |
| 12-01 09:11:23 | screener_pick_log | screen_stocks_live/screen_stocks admitted (returned_to_session) rank 2 |
| 12-01 13:26:30 | candidate_scoring_runs | buy board rank 1 (cutoff 13:26:30) |
| 12-01 14:34:35 | candidate_scoring_runs | buy board rank 1 (cutoff 14:34:35) |

<!-- generated:runs 105560 -->
| run cutoff (KST) | board | rank | readiness | used | not used | pending news | why no rank |
|---|---|---|---|---|---|---|---|
| 11-30 15:54:49 | buy | 1 | 0.600 | unknown (no factor detail stored) | unknown | 0 | - |
| 11-30 16:55:54 | buy | 1 | 0.600 | unknown (no factor detail stored) | unknown | 0 | - |
| 12-01 07:52:50 | buy | 1 | 0.700 | unknown (no factor detail stored) | unknown | 0 | - |
| 12-01 13:26:30 | buy | 1 | 0.700 | 7 | disclosure_direction,earnings_distance,news_direction | 0 | - |
| 12-01 14:34:35 | buy | 1 | 0.700 | 7 | disclosure_direction,earnings_distance,news_direction | 0 | - |

<!-- generated:coverage 105560 -->
| venue | segment | rows | full window | shortfall | first bar | last bar | first receipt | last receipt | batches | low | high |
|---|---|---|---|---|---|---|---|---|---|---|---|
| KRX | KRX_REGULAR | 390 | 390 | 0 | 09:00 | 15:29 | 09:11:07 | 15:30:57 | 75 | 148200.0 | 153000.0 |
| KRX | UNKNOWN | 40 | n/a | n/a | 15:30 | 20:09 | 15:36:05 | 20:10:58 | 9 | 149700.0 | 151000.0 |
| KRX | KRX_AFTER | 240 | 240 | 0 | 16:00 | 19:59 | 16:01:36 | 20:02:12 | 46 | 149300.0 | 151400.0 |
| NTX | NXT_PRE | 37 | 50 | 13 | 08:13 | 08:49 | 09:11:09 | 09:11:09 | 1 | 145600.0 | 146500.0 |
| NTX | UNKNOWN | 40 | n/a | n/a | 08:50 | 20:09 | 09:11:09 | 20:10:58 | 9 | 145900.0 | 150900.0 |
| NTX | NXT_OVERLAP | 380 | 380 | 0 | 09:00 | 15:19 | 09:11:09 | 15:21:15 | 73 | 145900.0 | 152900.0 |
| NTX | NXT_POST | 260 | 260 | 0 | 15:40 | 19:59 | 15:46:30 | 20:02:13 | 49 | 149300.0 | 151400.0 |

<!-- generated:daily 105560 -->
| day | open | high | low | close | volume |
|---|---|---|---|---|---|
| 11-27 | 145200.0 | 145400.0 | 142300.0 | 145000.0 | 640455.0 |
| 11-30 | 147700.0 | 147700.0 | 144300.0 | 145400.0 | 2202537.0 |
| 12-01 | 149000.0 | 153000.0 | 148200.0 | 150100.0 | 932915.0 |

<!-- generated:plan 105560 -->
- KR level-plan batches stored (any date): none
- stored plans for 105560 on kr/kr_nxt: none
- why no KR batch exists: unknown (missing source: Dagu run history of `at-level-plans`, not stored in the database)
- holdings: KR holdings snapshots start 12-01 14:33:39; brokers listing the symbol: none
- replay plan: buy limit 142300 (max 145400, qty 10, target 156900, stop 136100)
- replay NXT after-hours range: low 149300.0 high 151400.0 close 150900.0; KRX regular close 149700.0 (unrevised_auction_bar)
- replay entry: undeterminable (book_tape_not_read); bar touch of the limit: no bar reached it; outcome undeterminable (book_tape_not_read)

**Decision.** The system never made one. Scoring ranked 105560 **#1 on the buy board in all five runs** (11-30 15:54
through 12-01 14:34, readiness 0.6→0.7), so the rank did not change at the next run. No level plan existed (see shared
context); no proposal or order row for 105560 exists in the order ledgers or `order_proposals` for the window. The hk 7589 replay plan (buy limit 142,300, stop 136,100, target 156,900,
built from daily bars known by 16:30) is a plan *below* the market: the lowest stored low of any session
was 145,600 (NXT pre; coverage table), so no stored bar reached 142,300. The replay still reports
`undeterminable (book_tape_not_read)` because no book tape was read; the bar evidence is not a fill proof either way.

**Collection slot.** The pick log named 105560 at 07:21 and the 07:52 scoring run ranked it #1, yet the pre-open runs
(08:01–08:55) stored the same 43 symbols without it. Its first stored bars were received at **09:11:09**, in the first run
after the mover capture at 09:02:24 (priceTop, rank 7) and in the run that jumped from 43 to 150 symbols. That run
backfilled NXT pre bars 08:13–08:49 (37 of 50 minutes) and the regular session from 09:00; **08:00–08:12 NXT pre was
never stored** (shortfall 13). Which tier took or cut it in each run is **unknown: the collector's per-run target
report (`targets_tiers` / `targets_cuts`) is printed to the job log and not stored in the database**. The data cannot
tell a minute without trades from a minute that was not collected, so the shortfall is a count of missing rows, not a
count of lost trades.

**Outcome.** 11-30 close 145,400 → 12-01 open 149,000, high 153,000, low 148,200, close 150,100 (+3.2%). A held-or-not
position is not read here (KR holdings snapshots start 12-01 14:33; none lists 105560). Nothing was missed *by the plan*
(it could not have filled); what was missed is the pre-open NXT tape for a #1-ranked name.

**Next improvement.** Proposed hk task title: *"Persist every session-minutes run's target decisions (symbol, tier,
selected/cut, reason, run id) in an append-only table"* — it turns this case's central unknown (which tier cut
105560 before 09:10) into a query, for every symbol and day.

## Case 2 — 두산에너빌리티 034020 (received disclosure not reflected in scores; NXT not subscribed)

<!-- generated:timeline 034020 -->
| known (KST) | source | what |
|---|---|---|
| 11-30 07:20:54 | screener_pick_log | screen_stocks_live/screen_stocks admitted (returned_to_session) rank 9 |
| 11-30 15:54:39 | market_events/dart | disclosure event_date 2026-11-30 precision=date: 대규모기업집단현황공시[분기별공시(개별회사용)] |
| 11-30 15:54:49 | candidate_scoring_runs | buy board rank 6 (cutoff 15:54:49) |
| 11-30 15:54:49 | candidate_scoring_runs | sell board rank 18 (cutoff 15:54:49) |
| 11-30 16:20:54 | market_events/naver_disclosure | disclosure event_date 2026-11-30 precision=none: 두산에너빌리티(주) 단일판매ㆍ공급계약체결 |
| 11-30 16:55:54 | candidate_scoring_runs | buy board rank 4 (cutoff 16:55:54) |
| 11-30 16:55:54 | candidate_scoring_runs | sell board rank 11 (cutoff 16:55:54) |
| 11-30 18:31:54 | market_events/dart | disclosure event_date 2026-11-30 precision=date: 단일판매ㆍ공급계약체결 |
| 12-01 07:52:50 | candidate_scoring_runs | buy board rank 4 (cutoff 07:52:50) |
| 12-01 07:52:50 | candidate_scoring_runs | sell board rank none (cutoff 07:52:50) |
| 12-01 09:02:24 | intraday movers | first capture priceTop, best rank 10, 74 snapshots |
| 12-01 09:10:37 | session minutes | first stored KRX bars received (earliest bar 09:00:00, batch ...20261201T001028Z-468978f5) |
| 12-01 09:10:37 | session minutes | first stored NTX bars received (earliest bar 08:12:00, batch ...20261201T001028Z-468978f5) |
| 12-01 13:26:30 | candidate_scoring_runs | buy board rank 3 (cutoff 13:26:30) |
| 12-01 13:26:30 | candidate_scoring_runs | sell board rank none (cutoff 13:26:30) |
| 12-01 14:34:35 | candidate_scoring_runs | buy board rank 3 (cutoff 14:34:35) |
| 12-01 14:34:35 | candidate_scoring_runs | sell board rank 17 (cutoff 14:34:35) |

<!-- generated:runs 034020 -->
| run cutoff (KST) | board | rank | readiness | used | not used | pending news | why no rank |
|---|---|---|---|---|---|---|---|
| 11-30 15:54:49 | buy | 6 | 0.600 | unknown (no factor detail stored) | unknown | 0 | - |
| 11-30 15:54:49 | sell | 18 | 0.600 | unknown (no factor detail stored) | unknown | 0 | - |
| 11-30 16:55:54 | buy | 4 | 0.600 | unknown (no factor detail stored) | unknown | 0 | - |
| 11-30 16:55:54 | sell | 11 | 0.600 | unknown (no factor detail stored) | unknown | 0 | - |
| 12-01 07:52:50 | buy | 4 | 0.700 | unknown (no factor detail stored) | unknown | 0 | - |
| 12-01 07:52:50 | sell | none | 0.700 | unknown (no factor detail stored) | unknown | 0 | holdings_snapshot_stale |
| 12-01 13:26:30 | buy | 3 | 0.700 | 7 | disclosure_direction,earnings_distance,news_direction | 0 | - |
| 12-01 13:26:30 | sell | none | 0.700 | 7 | disclosure_direction,earnings_distance,news_direction | 0 | holdings_snapshot_stale |
| 12-01 14:34:35 | buy | 3 | 0.700 | 7 | disclosure_direction,earnings_distance,news_direction | 0 | - |
| 12-01 14:34:35 | sell | 17 | 0.700 | 7 | disclosure_direction,earnings_distance,news_direction | 0 | - |

<!-- generated:coverage 034020 -->
| venue | segment | rows | full window | shortfall | first bar | last bar | first receipt | last receipt | batches | low | high |
|---|---|---|---|---|---|---|---|---|---|---|---|
| KRX | KRX_REGULAR | 390 | 390 | 0 | 09:00 | 15:29 | 09:10:37 | 15:30:47 | 75 | 47500.0 | 49400.0 |
| KRX | UNKNOWN | 40 | n/a | n/a | 15:30 | 20:09 | 15:35:58 | 20:10:50 | 9 | 48400.0 | 49200.0 |
| KRX | KRX_AFTER | 240 | 240 | 0 | 16:00 | 19:59 | 16:01:29 | 20:02:06 | 46 | 48250.0 | 49400.0 |
| NTX | NXT_PRE | 38 | 50 | 12 | 08:12 | 08:49 | 09:10:37 | 09:10:37 | 1 | 48700.0 | 50300.0 |
| NTX | UNKNOWN | 40 | n/a | n/a | 08:50 | 20:09 | 09:10:37 | 20:10:51 | 8 | 48350.0 | 49200.0 |
| NTX | NXT_OVERLAP | 380 | 380 | 0 | 09:00 | 15:19 | 09:10:37 | 15:21:09 | 73 | 47500.0 | 49400.0 |
| NTX | NXT_POST | 260 | 260 | 0 | 15:40 | 19:59 | 15:46:21 | 20:02:06 | 49 | 48200.0 | 49400.0 |

<!-- generated:daily 034020 -->
| day | open | high | low | close | volume |
|---|---|---|---|---|---|
| 11-27 | 40550.0 | 44100.0 | 40550.0 | 43900.0 | 2063891.0 |
| 11-30 | 45650.0 | 46900.0 | 45100.0 | 46800.0 | 3551129.0 |
| 12-01 | 48850.0 | 49400.0 | 47500.0 | 48500.0 | 2868556.0 |

<!-- generated:plan 034020 -->
- KR level-plan batches stored (any date): none
- stored plans for 034020 on kr/kr_nxt: none
- why no KR batch exists: unknown (missing source: Dagu run history of `at-level-plans`, not stored in the database)
- holdings: KR holdings snapshots start 12-01 14:33:39; brokers listing the symbol: toss
- replay plan: buy limit 43350 (max 46800, qty 34, target 49500, stop 40650)
- replay NXT after-hours range: low 48200.0 high 49400.0 close 49200.0; KRX regular close 48400.0 (unrevised_auction_bar)
- replay entry: undeterminable (book_tape_not_read); bar touch of the limit: no bar reached it; outcome undeterminable (book_tape_not_read)

**Decision.** A 단일판매ㆍ공급계약체결 disclosure was received by us at **11-30 16:20:54** (Naver; provider time 16:15:20)
and again at 18:31:54 (DART, date precision only, no time). The scoring runs after it did **not use it**: in the 12-01
runs `disclosure_direction` is in the "not used" list and `earnings_distance`/`news_direction` too. Two stored facts
explain it: (1) the factor reads a direction from `raw_payload_json.impact_hint` and **none of the month's KR
disclosures has one** (table above), and (2) the DART row has neither `published_at` nor `provider_created_at`, so it has no
event time and is skipped before the direction is even looked at. Rank history: buy board 6 (11-30 15:54, before the
disclosure) → 4 (16:55) → 4 (07:52) → 3 → 3; the 15:54→16:55 move came after the receipt but the factor was not
used in either run, and the v1 run stored no factor detail, so **what moved the rank is unknown** (missing source: v1
factor values). No plan existed; no order or proposal row for 034020 exists in the KIS, Toss or live order ledgers or in `order_proposals` for the window.

**NXT.** The symbol is NXT-eligible (`kr_symbol_universe`, current value) but is not a P2 pilot symbol and is not in the
collector's fixed tier: that tier reads KIS holdings, manual holdings and the fixed list, and 034020 appears only in the
**Toss** holdings snapshot (manual holdings: no row). So before 09:10 it had no NXT minute collection (NXT pre
08:12–08:49 stored at 09:10:37, 12 minutes never stored). Whether fillwire subscribed its NXT book is **unknown**
(missing source: the fillwire book tape is not readable from the analysis host, and the subscription list is not in this
repository or database).

**Outcome.** 11-30 close 46,800 → 12-01 open 48,850 (+4.4% gap), high 49,400, close 48,500 (+3.6%). The stored NXT pre
range was 48,700–50,300, i.e. the first trading after the 16:20 disclosure happened in the window the system collected
last. The 14:34 run placed it on the sell board at rank 17 (holdings snapshot present only from 14:33); the 07:52 and
13:26 sell rows are `holdings_snapshot_stale`. No sell decision, plan or order followed.

**Next improvement.** Proposed hk task title: *"Rule-based KR disclosure direction: map DART/Naver report types
(e.g. 단일판매ㆍ공급계약체결) to impact_hint and give DART rows an event time, so `disclosure_direction` is used"* — a
fixed table, no model call (ROB-501).

## Case 3 — SK하이닉스 000660 (real NXT pre-market sell not reproducible by the after-hours-buy-only replay)

<!-- generated:timeline 000660 -->
| known (KST) | source | what |
|---|---|---|
| 11-28 18:31:18 | market_events/dart | disclosure event_date 2026-11-27 precision=date: 풍문또는보도에대한해명(미확정) |
| 11-28 18:31:18 | market_events/dart | disclosure event_date 2026-11-27 precision=date: 특수관계인에대한증여 |
| 11-28 18:31:18 | market_events/dart | disclosure event_date 2026-11-27 precision=date: 대규모기업집단현황공시[분기별공시(개별회사용)] |
| 11-29 15:18:58 | market_events/naver_disclosure | disclosure event_date 2026-11-27 precision=none: 에스케이하이닉스(주) 풍문 또는 보도에 대한 해명(미확정) |
| 11-30 06:15:14 | market_events/kis_ksd | dividend event_date 2026-11-30 precision=none: 000660 배당 기준일 |
| 11-30 07:20:54 | screener_pick_log | screen_stocks_live/screen_stocks admitted (returned_to_session) rank 1 |
| 11-30 15:46:11 | p2 pilot journal | claim buy NXT @1236000 book bid 1233000 ask 1236000 |
| 11-30 15:46:11 | p2 pilot journal | ack |
| 11-30 15:46:11 | p2 pilot journal | filled buy NXT @1236000 |
| 11-30 15:54:49 | candidate_scoring_runs | buy board rank 7 (cutoff 15:54:49) |
| 11-30 16:55:54 | candidate_scoring_runs | buy board rank none (cutoff 16:55:54) |
| 12-01 07:52:50 | candidate_scoring_runs | buy board rank none (cutoff 07:52:50) |
| 12-01 08:02:14 | session minutes | first stored NTX bars received (earliest bar 08:00:00, batch ...20261130T230149Z-b9816065) |
| 12-01 08:18:37 | p2 pilot journal | claim sell NXT @1276000 book bid 1276000 ask 1277000 |
| 12-01 08:18:37 | p2 pilot journal | ack |
| 12-01 08:18:37 | p2 pilot journal | filled sell NXT @1276000 |
| 12-01 09:02:24 | intraday movers | first capture priceTop, best rank 1, 74 snapshots |
| 12-01 09:10:29 | session minutes | first stored KRX bars received (earliest bar 09:00:00, batch ...20261201T001028Z-468978f5) |
| 12-01 10:00:34 | market_events/naver_disclosure | disclosure event_date 2026-12-01 precision=none: 에스케이하이닉스(주) 조회공시 요구(풍문 또는 보도) |
| 12-01 13:26:30 | candidate_scoring_runs | buy board rank none (cutoff 13:26:30) |
| 12-01 14:34:35 | candidate_scoring_runs | buy board rank none (cutoff 14:34:35) |
| 12-01 15:52:54 | market_events/dart | disclosure event_date 2026-12-01 precision=date: 조회공시요구(풍문또는보도) |
| 12-01 16:41:27 | market_events/naver_disclosure | disclosure event_date 2026-12-01 precision=none: 에스케이하이닉스(주) 조회공시 요구(풍문 또는 보도)에 대한 답변(부인) |
| 12-01 18:32:30 | market_events/dart | disclosure event_date 2026-12-01 precision=date: 조회공시요구(풍문또는보도)에대한답변(부인) |

<!-- generated:runs 000660 -->
| run cutoff (KST) | board | rank | readiness | used | not used | pending news | why no rank |
|---|---|---|---|---|---|---|---|
| 11-30 15:54:49 | buy | 7 | 0.188 | unknown (no factor detail stored) | unknown | 22 | - |
| 11-30 16:55:54 | buy | none | 0.194 | unknown (no factor detail stored) | unknown | 26 | below_minimum_readiness |
| 12-01 07:52:50 | buy | none | 0.163 | unknown (no factor detail stored) | unknown | 33 | below_minimum_readiness |
| 12-01 13:26:30 | buy | none | 0.137 | 7 | disclosure_direction,earnings_distance,news_direction | 41 | below_minimum_readiness |
| 12-01 14:34:35 | buy | none | 0.135 | 7 | disclosure_direction,earnings_distance,news_direction | 42 | below_minimum_readiness |

<!-- generated:coverage 000660 -->
| venue | segment | rows | full window | shortfall | first bar | last bar | first receipt | last receipt | batches | low | high |
|---|---|---|---|---|---|---|---|---|---|---|---|
| KRX | KRX_REGULAR | 390 | 390 | 0 | 09:00 | 15:29 | 09:10:29 | 15:30:41 | 75 | 1236000.0 | 1329000.0 |
| KRX | UNKNOWN | 40 | n/a | n/a | 15:30 | 20:09 | 15:35:52 | 20:10:44 | 9 | 1260000.0 | 1286000.0 |
| KRX | KRX_AFTER | 240 | 240 | 0 | 16:00 | 19:59 | 16:01:23 | 20:02:01 | 46 | 1244000.0 | 1288000.0 |
| NTX | NXT_PRE | 50 | 50 | 0 | 08:00 | 08:49 | 08:02:14 | 08:51:02 | 10 | 1237000.0 | 1287000.0 |
| NTX | UNKNOWN | 40 | n/a | n/a | 08:50 | 20:09 | 08:55:41 | 20:10:44 | 9 | 1262000.0 | 1286000.0 |
| NTX | NXT_OVERLAP | 380 | 380 | 0 | 09:00 | 15:19 | 09:10:29 | 15:21:05 | 73 | 1236000.0 | 1328000.0 |
| NTX | NXT_POST | 260 | 260 | 0 | 15:40 | 19:59 | 15:46:10 | 20:02:01 | 49 | 1244000.0 | 1288000.0 |

<!-- generated:daily 000660 -->
| day | open | high | low | close | volume |
|---|---|---|---|---|---|
| 11-27 | 1040000.0 | 1110000.0 | 1022000.0 | 1110000.0 | 3034278.0 |
| 11-30 | 1165000.0 | 1237000.0 | 1153000.0 | 1237000.0 | 7200230.0 |
| 12-01 | 1275000.0 | 1329000.0 | 1236000.0 | 1260000.0 | 5099314.0 |

<!-- generated:plan 000660 -->
- KR level-plan batches stored (any date): none
- stored plans for 000660 on kr/kr_nxt: none
- why no KR batch exists: unknown (missing source: Dagu run history of `at-level-plans`, not stored in the database)
- holdings: KR holdings snapshots start 12-01 14:33:39; brokers listing the symbol: none
- replay plan: buy limit 1191000 (max 1237000, qty 1, target 1329000, stop 1099000)
- replay NXT after-hours range: low 1244000.0 high 1288000.0 close 1286000.0; KRX regular close 1261000.0 (unrevised_auction_bar)
- replay entry: undeterminable (book_tape_not_read); bar touch of the limit: no bar reached it; outcome undeterminable (book_tape_not_read)

**What really happened (P2 NXT pilot journal, `review.kis_live_p2_nxt_events`).** One share was bought on 11-30 at
**15:46:11** in the NXT after-market at 1,236,000 (book bid 1,233,000 / ask 1,236,000) and sold on 12-01 at **08:18:37** in
the NXT pre-market at 1,276,000 (book bid 1,276,000 size 1,340 / ask 1,277,000). The 08:18 NXT bar (1,276,000–1,278,000)
is consistent with that price. Fill time is `[unverified]` in the journal (cost basis `reserved_upper_bound`); the only
book for the sell is the pilot's own claim-time snapshot.

**Why the replay cannot reproduce it.** The replay (hk 7589/7639): (1) judges **one buy** of a level plan whose order
goes live at or after the 16:30 decision and 16:00 — the real buy was at 15:46, before both; (2) exits only that
entry, ending at 20:00 of the **same day** — there is no overnight carry, so the next-morning NXT pre-market (08:00–08:50) is
outside every window it reads; (3) does not read holdings or the pilot journal, so a sell that nothing in the replay
bought is invisible; (4) decides with a different rule: the replay plan is a buy limit 1,191,000 (target 1,329,000, stop
1,099,000) below a market that traded 1,236,000–1,288,000 after hours, while the pilot alternates bid/ask by symbol
order and date; (5) has no book tape for the day: the tape exists from 12-01 only, so the 11-30 buy is
`undeterminable`, and for 12-01 the tape directory is not readable here, so every replay row says
`book_tape_not_read` (**unknown**, missing source: `/var/lib/fillwire-serve/kis-tape/kis-book/`).

**Decision.** For the system's own scoring: the buy board ranked 000660 #7 on 11-30 15:54 (policy v1) and **unranked
(`below_minimum_readiness`) from 11-30 16:55 on**, although it was the top mover (priceTop, best rank 1 over its 74
snapshots of 12-01, first captured 09:02:24). The cause is in the table: pending news links grew 22 → 26 → 33 → 41 → 42 and sit in the readiness
denominator (0.135–0.194 against a minimum of 0.5). No level plan existed. The pilot's sell came from the P2 rule, not
from scoring or a plan.

**Outcome.** The pilot round bought 1,236,000 and sold 1,276,000 (+40,000 gross per share, +3.2%, costs
reserved at the upper bound, not measured). 12-01 daily: open 1,275,000, high 1,329,000, low 1,236,000, close 1,260,000.
The replay's NXT after-hours range was 1,244,000–1,288,000.

**Next improvement.** Proposed hk task title: *"kr_session_replay: replay P2 pilot journal legs, including the
overnight carry into NXT pre-market, against the fillwire book tape, and compare its fill judgement with the broker fill"* —
the one test that shows whether the replay's fill judge agrees with a real NXT fill, which today it cannot because it
only judges its own same-day after-hours buy.

**Observation outside this case (not a proposal).** The readiness denominator counting pending news links kept the day's
top mover off the buy board for a day; the owner of candidate scoring should look at it, and a task can be cut from
this note if wanted.

## Unknown register

| Unknown | Missing source |
|---|---|
| Which session-minutes tier took or cut 105560 / 034020 before 09:10 | per-run target report (job log only; not stored) |
| Why no run is stored at 09:00 and 09:05 | Dagu run history |
| Why no KR level-plan batch exists | Dagu run history / registration state of `at-level-plans` |
| What moved 034020's rank 6 → 4 at 16:55 on 11-30 | v1 run stored no factor detail |
| Whether fillwire subscribed 034020 NXT books; 000660 book at 08:18 other than the pilot's snapshot | fillwire book tape (unreadable from this host) and subscription list |
| Exact fill time of the 000660 sell | journal says `[unverified]`; broker fill time not provided |
| Costs of the 000660 round | journal cost basis is `reserved_upper_bound` |
