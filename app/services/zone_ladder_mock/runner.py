"""One pass over the closed hourly signals and each active minute cursor."""

from decimal import Decimal
from types import SimpleNamespace

import httpx
import numpy as np

from app.services.brokers.binance.spot_demo.mcp_orders import OrderRefused, SymbolRules
from app.services.brokers.binance.spot_demo.zone_ladder import (
    ABORT,
    VENUE,
    CandleGap,
    Evidence,
    ExpectedHold,
    FillUnproven,
    MarketData,
    Orders,
    Trade,
    Unresolved,
    grid,
    make_leg,
    require_confirm,
    rules_for,
)
from research.fvg.detect import Box, contacts
from research.order_block.config import T2_MULT
from research.order_block.sim import rule_state, simulate

from .core import (
    BUDGET,
    FEE,
    HOUR,
    MAX_OPEN,
    MINUTE,
    SYMBOLS,
    WEIGHTS,
    ZERO,
    Bar,
    Zone,
    _series,
    decide,
    detect_latest,
    modeled_price,
)
from .journal import Episode, Journal, Leg

# The minutely Dagu run shares the demo account lock with the resident
# level-plan executor; wait inside its 55s timeout, then give up as busy.
ACCOUNT_LOCK_WAIT_SECONDS = 40.0


def ladder(zone: Zone, rules: SymbolRules) -> list[Leg]:
    return [
        make_leg(rules, f"buy-{i}", "buy", BUDGET * weight / price, price)
        for i, (level, weight) in enumerate(zip(zone.levels, WEIGHTS, strict=True))
        for price in (grid(level, rules.tick_size),)
        if price >= zone.stop
    ]


def _trades(
    legs: list[Leg], evidence: dict[str, Evidence | None], side: str
) -> list[Trade]:
    fills = []
    for leg in legs:
        view = evidence[leg.name]
        if leg.side == side and view is not None:
            fills.extend(view.trades)
    return fills


def _bought(legs: list[Leg], evidence: dict[str, Evidence | None], *, before=None):
    return [
        t
        for t in _trades(legs, evidence, "buy")
        if before is None or t.time_ms < before * 1000
    ]


def _sold(legs: list[Leg], evidence: dict[str, Evidence | None]):
    return _trades(legs, evidence, "sell")


def _remaining(episode: Episode, evidence: dict[str, Evidence | None]) -> Decimal:
    return sum(
        (t.qty - t.base_fee for t in _bought(episode.legs, evidence)), ZERO
    ) - sum((t.qty + t.base_fee for t in _sold(episode.legs, evidence)), ZERO)


def _performance(episode: Episode, evidence: dict[str, Evidence | None]) -> None:
    buys = [leg for leg in episode.legs if leg.side == "buy"]
    sells = _sold(episode.legs, evidence)
    received = sum((t.qty * t.price for t in sells), ZERO)
    if episode.dust is not None and episode.dust_price is not None:
        received += episode.dust * episode.dust_price
    bought = _bought(buys, evidence)
    spend = sum((t.qty * t.price for t in bought), ZERO)
    planned_risk = sum(
        (leg.qty * (leg.price - episode.zone.stop) for leg in buys), ZERO
    )
    episode.net_r = (received - spend - FEE * (received + spend)) / planned_risk


def _trigger(episode: Episode, bar: Bar, first_fill: int | None) -> None:
    if episode.target is None:
        raise ValueError("active_candidate_without_t1")
    if episode.zone.arm == "fvg" and episode.contact_hour is None:
        if bar.low <= episode.zone.top:
            episode.contact_hour = bar.start - bar.start % HOUR
        else:
            high = max(bar.high, episode.hour_high or bar.high)
            episode.hour_high = high
            if (bar.start + MINUTE) % HOUR == 0:
                episode.target = max(episode.target, high)
                episode.hour_high = None
    if episode.trigger in {"stop", "expiry"}:
        return
    after_t1 = episode.t1_done
    stop = episode.average if after_t1 else episode.zone.stop
    assert stop is not None
    target = (
        stop + Decimal(str(T2_MULT)) * (episode.target - stop)
        if after_t1
        else episode.target
    )
    trigger = decide(
        bar,
        expiry=episode.zone.expiry,
        first_fill=first_fill,
        stop=stop,
        target=target,
        after_t1=after_t1,
    )
    if trigger is None or (episode.trigger is not None and trigger in {"t1", "t2"}):
        return
    episode.trigger = trigger
    episode.trigger_minute = bar.start
    episode.trigger_price = (
        target if trigger in {"t1", "t2"} else modeled_price(trigger, bar, stop)
    )
    if trigger == "t1":
        episode.t1_bar = bar.low, bar.high


def _stage_t1(episode: Episode, evidence: dict[str, Evidence | None]) -> None:
    if episode.first_exit_qty is not None:
        return
    eligible = _bought(episode.legs, evidence, before=episode.trigger_minute)
    size = sum((t.qty for t in eligible), ZERO)
    if size <= 0:
        raise Unresolved("first_fill_time_unproven")
    episode.average = sum((t.qty * t.price for t in eligible), ZERO) / size
    episode.first_exit_qty = sum((t.qty - t.base_fee for t in eligible), ZERO) / 2


def _finish_t1(episode: Episode, fill_ms: int, *, signal_only: bool = False) -> None:
    assert episode.average is not None and episode.target is not None
    assert episode.t1_bar is not None and episode.trigger_minute is not None
    signal_exit = None
    # The closed signal is dispatched in the following minute. A fill after
    # another candle closed must not retroactively promote the signal low.
    if fill_ms < (episode.trigger_minute + 2 * MINUTE) * 1000:
        low, high = episode.t1_bar
        t2 = episode.average + Decimal(str(T2_MULT)) * (
            episode.target - episode.average
        )
        if low <= episode.average:
            signal_exit = ("stop", episode.average)
        elif high >= t2:
            signal_exit = ("t2", t2)
    if signal_exit is None and signal_only:
        return
    episode.t1_done = True
    episode.trigger, episode.trigger_price = signal_exit or (None, None)


def _latest_target(legs: list[Leg], target: str) -> Leg | None:
    return next(
        (
            leg
            for leg in reversed(legs)
            if leg.side == "sell"
            and (leg.name == target or leg.name.startswith(f"{target}-"))
        ),
        None,
    )


class Runner:
    def __init__(
        self,
        market: MarketData,
        orders: Orders,
        journal: Journal,
        *,
        account_ref: str,
        output=print,
    ):
        self.market = market
        self.orders = orders
        self.journal = journal
        self.account_ref = account_ref
        self.output = output

    async def save(self, episode: Episode, *, dry_run: bool) -> None:
        if not dry_run:
            await self.journal.save(self.account_ref, episode)

    async def run(self, now: int, *, dry_run: bool, confirm: bool) -> bool:
        if not dry_run:
            require_confirm(confirm)
            async with self.orders.recorder.account_lock(
                venue=VENUE,
                account_ref=self.account_ref,
                wait_seconds=ACCOUNT_LOCK_WAIT_SECONDS,
            ):
                # The bounded wait can cross a minute boundary; decide as of
                # the freshest time so admit does not miss a just-closed bar.
                now = max(now, int(self.orders.clock()))
                return await self._pass(now, dry_run=False, confirm=confirm)
        return await self._pass(now, dry_run=True, confirm=False)

    async def _pass(self, now: int, *, dry_run: bool, confirm: bool) -> bool:
        hour = now - now % HOUR
        episodes = await self.journal.list(self.account_ref, since=hour)
        failed = set()
        for episode in episodes:
            if episode.active:
                try:
                    await self.advance(episode, now, dry_run=dry_run, confirm=confirm)
                except Exception as exc:
                    self._error(episode.zone.key, exc)
                    if not isinstance(exc, ExpectedHold):
                        failed.add(episode.zone.symbol)

        seen = {episode.zone.key for episode in episodes}
        active = {episode.zone.symbol for episode in episodes if episode.active}
        for symbol in SYMBOLS:
            if symbol in failed:
                continue
            try:
                hours = await self.market.bars(symbol, HOUR, hour - 200 * HOUR, hour)
                for zone in detect_latest(symbol, hours):
                    if zone.key in seen:
                        continue
                    episode = await self.admit(zone, active, now, dry_run=dry_run)
                    if episode.active:
                        active.add(symbol)
                        await self.advance(
                            episode, now, dry_run=dry_run, confirm=confirm
                        )
            except Exception as exc:
                self._error(symbol, exc)
                if not isinstance(exc, ExpectedHold):
                    failed.add(symbol)
        for episode in episodes:
            if now >= episode.zone.expiry and episode.reporting_pending:
                try:
                    await self.record_contact(episode, dry_run=dry_run)
                except Exception as exc:
                    self._error(episode.zone.key, exc)

        return not failed

    def _error(self, key: str, exc: Exception) -> None:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in ABORT:
            raise exc
        if isinstance(exc, OrderRefused):
            reason = exc.code
        elif isinstance(exc, httpx.HTTPStatusError):
            reason = f"{type(exc).__name__}: HTTP {exc.response.status_code}"
        elif isinstance(exc, httpx.HTTPError):
            reason = type(exc).__name__
        else:
            reason = f"{type(exc).__name__}: {exc}"
        self.output(f"{key} 처리 보류 ({reason})")

    async def admit(
        self,
        zone: Zone,
        active: set[str],
        now: int,
        *,
        dry_run: bool,
    ) -> Episode:
        reason = zone.exclusion
        if reason is None and zone.symbol in active:
            reason = "symbol_cap"
        if reason is None and len(active) >= MAX_OPEN:
            reason = "candidate_cap"
        legs = []
        if reason is None:
            try:
                rules = rules_for(zone.symbol, await self.market.info(zone.symbol))
                legs = ladder(zone, rules)
                if len(legs) != len(WEIGHTS):
                    reason = "invalid_ladder_grid"
            except OrderRefused as exc:
                reason = exc.code
        if reason is None:
            # A late process must not trade a box that already made first contact.
            minutes = await self.market.bars(
                zone.symbol,
                MINUTE,
                zone.formed,
                now - now % MINUTE,
            )
            if any(bar.low <= zone.top for bar in minutes):
                reason = "contact_before_dispatch"
            elif not dry_run:
                try:
                    await self.orders.preflight(zone, legs)
                except OrderRefused as exc:
                    reason = exc.code
        episode = Episode(
            zone=zone,
            cursor=zone.formed,
            status=reason or "active",
            legs=legs if reason is None else [],
            target=zone.t1,
            contact={"untouched": zone.formed},
        )
        self.output(f"{zone.key} {episode.status}")
        await self.save(episode, dry_run=dry_run)
        return episode

    async def advance(
        self,
        episode: Episode,
        now: int,
        *,
        dry_run: bool,
        confirm: bool,
    ) -> None:
        zone = episode.zone
        evidence = {}
        unresolved = []
        for leg in episode.legs:
            try:
                evidence[leg.name] = await self.orders.read(
                    zone,
                    leg,
                    dry_run=dry_run,
                    siblings=episode.legs,
                )
            except (
                Unresolved,
                ValueError,
                KeyError,
                ArithmeticError,
                httpx.HTTPError,
            ) as exc:
                self._error(f"{zone.key} {leg.name}", exc)
                if isinstance(exc, FillUnproven):
                    evidence[leg.name] = exc.order
                unresolved.append(exc)
        if not dry_run:
            # Only an explicit None proves no claim. A failed lookup has no key.
            retained = []
            for leg in episode.legs:
                kind, _, stamp = leg.name.partition("-")
                if (
                    leg.side == "sell"
                    and kind in {"stop", "expiry"}
                    and stamp.isdecimal()
                    and int(stamp) < now // MINUTE
                    and leg.name in evidence
                    and evidence[leg.name] is None
                ):
                    continue
                retained.append(leg)
            if len(retained) != len(episode.legs):
                episode.legs = retained
                await self.save(episode, dry_run=False)
        if unresolved:
            if now >= zone.expiry:
                # A known resting order can be cancelled independently. Even a
                # successful cancel cannot prove unknown legs held no inventory.
                await self._cancel_open(
                    episode, evidence, keep=None, dry_run=dry_run, confirm=confirm
                )
            raise Unresolved(
                str(unresolved[0])
                if isinstance(unresolved[0], Unresolved)
                else "order_evidence_pending"
            ) from None
        if (
            episode.trigger is not None
            and any(
                leg.side == "sell" and evidence[leg.name] is not None
                for leg in episode.legs
            )
            and _remaining(episode, evidence) == ZERO
            and all(view is None or view.terminal for view in evidence.values())
        ):
            await self._close(episode, evidence, episode.trigger, dry_run=dry_run)
            return
        first_fill = min(
            (t.time_ms // 60000 * MINUTE for t in _bought(episode.legs, evidence)),
            default=None,
        )
        first_exit = _latest_target(episode.legs, "t1")
        t1_fill_ms = None
        if first_exit is not None:
            proof = evidence[first_exit.name]
            if proof is not None and proof.terminal and proof.qty == first_exit.qty:
                t1_fill_ms = max(t.time_ms for t in proof.trades)
        if episode.trigger not in {"stop", "expiry"}:
            end = min(now - now % MINUTE, zone.expiry)
            start = episode.cursor
            if episode.trigger == "t1" and t1_fill_ms is not None:
                fill_start = t1_fill_ms // (MINUTE * 1000) * MINUTE
                # A late GET can prove a fill in a candle read under the old stop.
                start = min(start, max(zone.formed, fill_start))
            try:
                minutes = await self.market.bars(zone.symbol, MINUTE, start, end)
            except CandleGap:
                if now < zone.expiry:
                    raise
                episode.data_issue = "gap_minutes"
                episode.trigger, episode.trigger_price = "expiry", None
                minutes = []
            for bar in minutes:
                bar_end = bar.start + MINUTE
                episode.cursor = max(episode.cursor, bar_end)
                if bar_end == zone.expiry:
                    episode.expiry_close = bar.close
                if (
                    not any(
                        leg.side == "buy"
                        and (view := evidence[leg.name])
                        and view.order_id
                        for leg in episode.legs
                    )
                    and not episode.t1_done
                    and bar.low <= zone.top
                ):
                    episode.status = "contact_before_dispatch"
                    await self.save(episode, dry_run=dry_run)
                    self.output(f"{zone.key} {episode.status}")
                    return
                if (
                    episode.trigger == "t1"
                    and t1_fill_ms is not None
                    and t1_fill_ms < bar_end * 1000
                ):
                    _finish_t1(episode, t1_fill_ms)
                had_trigger = episode.trigger is not None
                _trigger(episode, bar, first_fill)
                if episode.trigger in {"stop", "expiry"}:
                    break
                # A held target has no sell leg. Replay its whole backlog
                # before retrying, even when the balance has recovered.
                if (
                    not had_trigger
                    and episode.trigger is not None
                    and now < zone.expiry
                    and not any(leg.side == "sell" for leg in episode.legs)
                ):
                    break
        if (
            episode.trigger == "t1"
            and t1_fill_ms is not None
            and episode.trigger_minute is not None
            and t1_fill_ms
            < min(zone.expiry, episode.trigger_minute + 2 * MINUTE) * 1000
        ):
            _finish_t1(episode, t1_fill_ms, signal_only=True)
        if now >= zone.expiry and episode.trigger != "stop":
            episode.trigger, episode.trigger_price = "expiry", episode.expiry_close
        await self.save(episode, dry_run=dry_run)

        if episode.trigger is None:
            if episode.t1_done:
                return
            for leg in episode.legs:
                if evidence[leg.name] is None:
                    await self._send(zone, leg, dry_run=dry_run, confirm=confirm)
            return

        keep = episode.trigger
        target = _latest_target(episode.legs, keep) if keep in {"t1", "t2"} else None
        if not await self._cancel_open(
            episode,
            evidence,
            keep=target.name if target else None,
            dry_run=dry_run,
            confirm=confirm,
        ):
            if not dry_run:
                raise Unresolved("cancel_evidence_pending")
            return

        remaining = _remaining(episode, evidence)
        if remaining < ZERO:
            raise Unresolved("negative_evidence_inventory")
        if remaining == ZERO:
            await self._close(episode, evidence, keep, dry_run=dry_run)
            return
        inventory = remaining
        rules = rules_for(zone.symbol, await self.market.info(zone.symbol))
        if remaining < rules.min_qty or grid(remaining, rules.step_size) == 0:
            episode.dust = remaining
            episode.dust_reason = "lot_size"
            episode.dust_price = await self.market.bid(zone.symbol)
            await self._close(episode, evidence, keep, dry_run=dry_run)
            return
        if keep == "t1":
            if episode.t1_refusal is not None:
                return
            _stage_t1(episode, evidence)
        minute = now // MINUTE
        name = keep if keep in {"t1", "t2"} else f"{keep}-{minute}"
        if target is not None:
            target_view = evidence[target.name]
            if (
                target_view is not None
                and target_view.terminal
                and not target_view.order_id
            ):
                name = f"{keep}-{minute}"
            else:
                name = target.name
        existing = next((leg for leg in episode.legs if leg.name == name), None)
        if existing:
            if evidence[name] is None:
                await self._send_exit(
                    episode,
                    existing,
                    inventory,
                    rules,
                    minute,
                    dry_run=dry_run,
                    confirm=confirm,
                )
            elif evidence[name].terminal and keep == "t2":
                self.output(f"{zone.key} t2 잔량 {remaining}")
            return
        price = episode.trigger_price
        tif = "GTC"
        if keep in {"stop", "expiry"}:
            bid = await self.market.bid(zone.symbol)
            price = min(price, bid) if price is not None else bid
            tif = "IOC"
        assert price is not None
        if keep == "t1":
            assert episode.first_exit_qty is not None
            remaining = min(remaining, episode.first_exit_qty)
        price = grid(price, rules.tick_size, up=tif == "GTC")
        if (
            tif == "IOC"
            and grid(remaining, rules.step_size) * price < rules.min_notional
        ):
            episode.dust = remaining
            episode.dust_reason = "min_notional"
            episode.dust_price = price
            await self._close(episode, evidence, keep, dry_run=dry_run)
            return
        try:
            leg = make_leg(rules, name, "sell", remaining, price, tif)
        except OrderRefused as exc:
            if keep != "t1" or exc.code not in {"qty_below_min", "below_min_notional"}:
                raise
            episode.t1_refusal = exc.code
            self.output(f"{zone.key} t1 처리 보류 ({exc.code})")
            await self.save(episode, dry_run=dry_run)
            return
        await self._send_exit(
            episode,
            leg,
            inventory,
            rules,
            minute,
            dry_run=dry_run,
            confirm=confirm,
        )

    async def _send_exit(
        self,
        episode: Episode,
        leg: Leg,
        inventory: Decimal,
        rules: SymbolRules,
        minute: int,
        *,
        dry_run: bool,
        confirm: bool,
    ) -> None:
        zone = episode.zone
        if dry_run:
            await self._send(zone, leg, dry_run=True, confirm=False)
            return
        # Try the full exit first. At the deadline at most one smaller IOC
        # may follow a pre-record hold, with a fresh balance and ownership check.
        for retry in (False, True):
            if leg not in episode.legs:
                episode.legs.append(leg)
                await self.save(episode, dry_run=False)
            try:
                accepted = await self._send(
                    zone, leg, dry_run=False, confirm=confirm, inventory=inventory
                )
            except ExpectedHold as hold:
                if leg.tif == "IOC" and episode.shortage_minute is None:
                    episode.shortage_minute = minute
                # A prior crash between record and claim leaves an immutable
                # planned intent. Keep its exact leg until a new minute ID.
                cid = self.orders.cid(zone, leg)
                if await self.orders.recorder.get(cid, read_only=True) is not None:
                    await self.save(episode, dry_run=False)
                    raise
                episode.legs.remove(leg)
                await self.save(episode, dry_run=False)
                if (
                    leg.tif != "IOC"
                    or episode.shortage_minute is None
                    or minute - episode.shortage_minute < HOUR // MINUTE
                ):
                    raise
                qty = grid(hold.available, rules.step_size)
                if qty < rules.min_qty or qty * leg.price < rules.min_notional:
                    episode.dust_price = await self.market.bid(zone.symbol)
                    episode.status = "exit_unfunded"
                    episode.dust = inventory
                    episode.dust_reason = str(hold)
                    episode.net_r = None
                    self.output(f"{zone.key} {episode.status} {hold}")
                    await self.save(episode, dry_run=False)
                    return
                if retry:
                    raise
                leg = make_leg(rules, leg.name, "sell", qty, leg.price, "IOC")
            else:
                if (
                    accepted
                    and episode.shortage_minute is not None
                    and leg.qty == grid(inventory, rules.step_size)
                ):
                    episode.shortage_minute = None
                    await self.save(episode, dry_run=False)
                return

    async def _cancel_open(
        self,
        episode: Episode,
        evidence: dict[str, Evidence | None],
        *,
        keep: str | None,
        dry_run: bool,
        confirm: bool,
    ) -> bool:
        clear = True
        for leg in episode.legs:
            view = evidence.get(leg.name)
            if view is None or view.terminal or leg.name == keep:
                continue
            self.output(f"{episode.zone.key} {leg.name} 취소")
            if dry_run:
                clear = False
                continue
            try:
                await self.orders.cancel(episode.zone, leg, confirm=confirm)
                proof = await self.orders.read(
                    episode.zone,
                    leg,
                    dry_run=False,
                    siblings=episode.legs,
                )
            except (
                Unresolved,
                ValueError,
                KeyError,
                ArithmeticError,
                httpx.HTTPError,
            ) as exc:
                self._error(f"{episode.zone.key} {leg.name}", exc)
                clear = False
                continue
            evidence[leg.name] = proof
            if proof is None or not proof.terminal:
                clear = False
        return clear

    async def _send(
        self,
        zone: Zone,
        leg: Leg,
        *,
        dry_run: bool,
        confirm: bool,
        inventory: Decimal | None = None,
    ) -> bool:
        self.output(f"{zone.key} {leg.name} {leg.qty} @ {leg.price}")
        if dry_run:
            return False
        return await self.orders.submit(zone, leg, confirm=confirm, inventory=inventory)

    async def _close(
        self,
        episode: Episode,
        evidence: dict[str, Evidence | None],
        keep: str,
        *,
        dry_run: bool,
    ) -> None:
        episode.shortage_minute = None
        _performance(episode, evidence)
        if episode.t1_done:
            episode.status = {"stop": "t1_be", "t2": "t1_t2", "expiry": "t1_expiry"}[
                keep
            ]
        elif keep == "expiry":
            episode.status = (
                "expiry_open" if _bought(episode.legs, evidence) else "unfilled"
            )
        else:
            episode.status = "stopped"
        self.output(f"{episode.zone.key} 종결 {episode.status} 순R {episode.net_r}")
        await self.save(episode, dry_run=dry_run)

    async def record_contact(self, episode: Episode, *, dry_run: bool) -> None:
        zone = episode.zone
        hours = await self.market.bars(zone.symbol, HOUR, zone.formed, zone.expiry)
        series = _series(zone.symbol, hours)
        box = Box(
            zone.sign,
            -1,
            zone.formed,
            float(zone.top),
            float(zone.bottom),
            float(zone.stop),
            -1,
            len(hours),
        )
        episode.contact = contacts(series, box)
        if zone.arm == "ob":
            sign = zone.sign
            hi, lo = (series.h, series.lo) if sign > 0 else (-series.lo, -series.h)
            episode.ob_state = rule_state(
                (sign * series.o, hi, lo, sign * series.c),
                box,
            )
        if episode.legs and not episode.research_done:
            try:
                minutes = await self.market.bars(
                    zone.symbol, MINUTE, zone.formed, zone.expiry
                )
            except CandleGap:
                pass
            else:
                episode.research_r = _simulate_research(zone, hours, minutes)
                episode.research_done = True
        episode.contact_done = True
        await self.save(episode, dry_run=dry_run)


def _simulate_research(
    zone: Zone, hours: list[Bar], minutes: list[Bar]
) -> Decimal | None:
    target = zone.t1
    if zone.arm == "fvg":
        # hk 8916 takes the max of the confirming high and complete hours
        # preceding the first hour whose low touches the box.
        assert target is not None
        for hour in hours:
            if hour.low <= zone.top:
                break
            target = max(target, hour.high)
    if target is None or target <= zone.top:
        return None
    view = tuple(
        np.array([float(getattr(bar, field)) for bar in minutes])
        for field in ("open", "high", "low", "close")
    )
    candidate = SimpleNamespace(
        **{
            name: float(getattr(zone, name))
            for name in ("top", "mid", "bottom", "stop", "risk")
        },
        t1=float(target),
    )
    outcome = simulate(view, candidate, 0, 60)
    return Decimal(str(outcome["net_R"])) if outcome["status"] == "ok" else None
