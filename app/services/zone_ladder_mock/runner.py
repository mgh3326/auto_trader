"""One pass over the closed hourly signals and each active minute cursor."""

from decimal import Decimal
from types import SimpleNamespace

import httpx
import numpy as np

from app.services.brokers.binance.spot_demo.mcp_orders import OrderRefused, SymbolRules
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
from .venue import (
    ABORT,
    CandleGap,
    Evidence,
    MarketData,
    Orders,
    Trade,
    Unresolved,
    grid,
    make_leg,
    require_confirm,
    rules_for,
)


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


def _finish_t1(episode: Episode) -> None:
    episode.t1_done = True
    episode.trigger = None
    assert episode.average is not None and episode.target is not None
    assert episode.t1_bar is not None and episode.trigger_minute is not None
    low, high = episode.t1_bar
    t2 = episode.average + Decimal(str(T2_MULT)) * (episode.target - episode.average)
    if low <= episode.average:
        episode.trigger, episode.trigger_price = "stop", episode.average
    elif high >= t2:
        episode.trigger, episode.trigger_price = "t2", t2
    elif episode.trigger_minute + MINUTE == episode.zone.expiry:
        episode.trigger, episode.trigger_price = "expiry", episode.expiry_close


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
                venue="binance_spot_demo",
                account_ref=self.account_ref,
            ):
                return await self._pass(now, dry_run=False, confirm=confirm)
        return await self._pass(now, dry_run=True, confirm=False)

    async def _pass(self, now: int, *, dry_run: bool, confirm: bool) -> bool:
        hour = now - now % HOUR
        episodes = await self.journal.list(self.account_ref, since=hour)
        failed = set()
        for episode in episodes:
            try:
                if episode.active:
                    await self.advance(episode, now, dry_run=dry_run, confirm=confirm)
                if now >= episode.zone.expiry and not episode.contact_done:
                    await self.record_contact(episode, dry_run=dry_run)
            except Exception as exc:
                self._error(episode.zone.key, exc)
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
                failed.add(symbol)
        return not failed

    def _error(self, key: str, exc: Exception) -> None:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in ABORT:
            raise exc
        reason = exc.code if isinstance(exc, OrderRefused) else type(exc).__name__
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
                evidence[leg.name] = await self.orders.read(zone, leg, dry_run=dry_run)
            except (
                Unresolved,
                ValueError,
                KeyError,
                ArithmeticError,
                httpx.HTTPError,
            ) as exc:
                self._error(f"{zone.key} {leg.name}", exc)
                unresolved.append(exc)
        if unresolved:
            if now >= zone.expiry:
                if episode.trigger != "stop":
                    episode.trigger, episode.trigger_price = (
                        "expiry",
                        episode.expiry_close,
                    )
                await self.save(episode, dry_run=dry_run)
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
        first_exit = next((leg for leg in episode.legs if leg.name == "t1"), None)
        if first_exit and episode.trigger == "t1":
            proof = evidence[first_exit.name]
            if proof and proof.terminal and proof.qty == first_exit.qty:
                _finish_t1(episode)
        if episode.trigger not in {"stop", "expiry"}:
            end = min(now - now % MINUTE, zone.expiry)
            try:
                minutes = await self.market.bars(
                    zone.symbol, MINUTE, episode.cursor, end
                )
            except CandleGap:
                if now < zone.expiry:
                    raise
                episode.data_issue = "gap_minutes"
                episode.trigger, episode.trigger_price = "expiry", None
                minutes = []
            for bar in minutes:
                episode.cursor = bar.start + MINUTE
                if episode.cursor == zone.expiry:
                    episode.expiry_close = bar.close
                if (
                    not any(view is not None for view in evidence.values())
                    and not episode.t1_done
                    and bar.low <= zone.top
                ):
                    episode.status = "contact_before_dispatch"
                    await self.save(episode, dry_run=dry_run)
                    self.output(f"{zone.key} {episode.status}")
                    return
                _trigger(episode, bar, first_fill)
                if episode.trigger is not None:
                    # Dispatch at the first action; a working target may yield
                    # to a later stop or expiry on subsequent passes.
                    if episode.trigger in {"stop", "expiry"}:
                        break
                    if now < zone.expiry and not any(
                        leg.side == "sell" for leg in episode.legs
                    ):
                        break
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
        if not await self._cancel_open(
            episode,
            evidence,
            keep=keep,
            dry_run=dry_run,
            confirm=confirm,
        ):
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
            await self._close(episode, evidence, keep, dry_run=dry_run)
            return
        if keep == "t1":
            _stage_t1(episode, evidence)
        name = keep if keep in {"t1", "t2"} else f"{keep}-{now // MINUTE}"
        existing = next((leg for leg in episode.legs if leg.name == name), None)
        if existing:
            if evidence[name] is None:
                await self._send(
                    zone,
                    existing,
                    dry_run=dry_run,
                    confirm=confirm,
                    inventory=remaining,
                )
            elif evidence[name].terminal and keep == "t2":
                # The same target must never be reissued after a terminal result.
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
        leg = make_leg(rules, name, "sell", remaining, price, tif)
        episode.legs.append(leg)
        await self.save(episode, dry_run=dry_run)
        await self._send(
            zone,
            leg,
            dry_run=dry_run,
            confirm=confirm,
            inventory=inventory,
        )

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
                proof = await self.orders.read(episode.zone, leg, dry_run=False)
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
    ) -> None:
        self.output(f"{zone.key} {leg.name} {leg.qty} @ {leg.price}")
        if not dry_run:
            await self.orders.submit(zone, leg, confirm=confirm, inventory=inventory)

    async def _close(
        self,
        episode: Episode,
        evidence: dict[str, Evidence | None],
        keep: str,
        *,
        dry_run: bool,
    ) -> None:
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
        if episode.legs:
            try:
                minutes = await self.market.bars(
                    zone.symbol, MINUTE, zone.formed, zone.expiry
                )
            except CandleGap:
                episode.data_issue = "gap_minutes"
            else:
                episode.research_r = _simulate_research(zone, hours, minutes)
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
