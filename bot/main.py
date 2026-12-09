"""Punto de entrada del cron: ejecuta UNA pasada de mantenimiento del grid.

Códigos de salida:
  0  ok (con o sin cambios)
  1  error inesperado
  2  configuración incoherente / grid no inicializado
  3  freno de seguridad disparado (el bot queda PARADO)
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from html import escape as _esc

from . import equitylog, risk, trend
from .accounting import TradeSummary, summarize_new_trades
from .config import Config, load_config
from .exchange import Exchange, TRANSIENT_EXCEPTIONS
from .logging_setup import setup_logging
from .notify import Notifier
from .state import BotState, load_state, save_state
from .strategy import reconcile
from .strategy_trend import reconcile_trend

_TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}

log = setup_logging()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _due(last_iso: str, period_days: float) -> bool:
    """True si han pasado `period_days` desde `last_iso` (o si nunca se hizo)."""
    if not last_iso:
        return True
    try:
        last = datetime.fromisoformat(last_iso)
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return _now() - last >= timedelta(days=period_days)


def _clamp_step(current: float, target: float, max_step_pct: float) -> float:
    """Mueve `current` hacia `target` como mucho un `max_step_pct` relativo."""
    if current <= 0:
        return target
    lo = current * (1.0 - max_step_pct)
    hi = current * (1.0 + max_step_pct)
    return max(lo, min(hi, target))


def _apply_compounding(cfg: Config, state: BotState, equity: float, min_notional: float) -> float:
    """Recalcula el valor por orden si toca (compounding). Devuelve el valor vigente.

    El tamaño de orden sigue proporcionalmente al equity respecto al inicial:
    si el equity sube un 10%, las órdenes nuevas suben un 10% (con tope por
    recálculo y suelo en el mínimo del exchange). Si baja, se reduce (de-risk).
    """
    ov = state.order_value_quote or cfg.sizing.order_value_quote
    if not cfg.compounding.enabled:
        return ov
    if not _due(state.last_resize_iso, cfg.compounding.every_days):
        return ov

    base_ov = cfg.sizing.order_value_quote
    if state.start_equity > 0:
        target = base_ov * (equity / state.start_equity)
    else:
        target = base_ov
    ov_new = _clamp_step(ov, target, cfg.compounding.max_step_pct)
    ov_new = max(ov_new, min_notional * 1.5)  # nunca por debajo del mínimo con margen

    if abs(ov_new - ov) / max(ov, 1e-9) > 1e-6:
        log.info("Compounding: valor/orden %.2f -> %.2f (equity %.2f)", ov, ov_new, equity)
    state.last_resize_iso = _now().isoformat(timespec="seconds")
    return ov_new


def run_tick(config_path: str = "config.yaml") -> int:
    cfg = load_config(config_path)
    notifier = Notifier(cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id)
    state = load_state(cfg.secrets.state_dir)

    init_cmd = "init_trend" if cfg.strategy == "trend" else "init_grid"

    if state.halted:
        log.warning(
            "Bot PARADO (%s). No se opera. Ejecuta `python -m scripts.%s --yes` para reanudar.",
            state.halt_reason or "sin motivo registrado", init_cmd,
        )
        return 0

    if cfg.runtime.dry_run:
        log.warning("dry_run=true: se calcula todo pero NO se envían órdenes.")

    ex = Exchange(
        cfg.secrets.binance_api_key,
        cfg.secrets.binance_api_secret,
        testnet=cfg.secrets.binance_testnet,
        dry_run=cfg.runtime.dry_run,
    )
    mi = ex.market_info(cfg.symbol)

    # --- Coherencia de la configuración activa --------------------
    if not state.grid_id:
        msg = f"No hay configuración inicializada. Ejecuta: python -m scripts.{init_cmd} --yes"
        log.error(msg)
        notifier.send("⚠️ " + msg)
        return 2
    if state.grid_id != cfg.grid_id:
        msg = (
            f"config.yaml cambió (id {state.grid_id} -> {cfg.grid_id}). "
            f"El bot no opera sobre una configuración antigua. Ejecuta {init_cmd} de nuevo."
        )
        log.error(msg)
        notifier.send("⚠️ " + msg)
        return 2

    # --- Equity, precio, balances --------------------------------
    equity, price, bal = ex.equity_quote(cfg.symbol)
    log.info(
        "equity=%.2f %s | price=%.6g | base=%.8f | quote=%.2f",
        equity, mi.quote, price, bal["total_base"], bal["total_quote"],
    )

    # --- Frenos de seguridad -------------------------------------
    if cfg.strategy == "trend":
        # En trend el control de drawdown es el propio trailing stop; aquí solo
        # queda el suelo duro de capital como backstop catastrófico.
        decision = risk.evaluate(
            equity_quote=equity,
            price=price,
            grid_lower=0.0,
            grid_upper=1e18,
            min_equity_quote=cfg.risk.min_equity_quote,
            max_drawdown_pct=100.0,
            price_band_buffer_pct=0.0,
            peak_equity=state.peak_equity or equity,
        )
    else:
        decision = risk.evaluate(
            equity_quote=equity,
            price=price,
            grid_lower=cfg.grid.lower,
            grid_upper=cfg.grid.upper,
            min_equity_quote=cfg.risk.min_equity_quote,
            max_drawdown_pct=cfg.risk.max_drawdown_pct,
            price_band_buffer_pct=cfg.risk.price_band_buffer_pct,
            peak_equity=state.peak_equity or equity,
        )
    state.peak_equity = decision.new_peak_equity

    if decision.action == "halt":
        log.error("FRENO DE SEGURIDAD: %s", decision.reason)
        canceled = 0
        try:
            canceled = ex.cancel_all(cfg.symbol)
        except Exception as exc:  # noqa: BLE001 - queremos parar sí o sí
            log.exception("No se pudieron cancelar todas las órdenes: %s", exc)

        sold = 0.0
        if decision.flatten and cfg.risk.flatten_on_downside_halt:
            try:
                free_base = ex.balances(mi.base, mi.quote)["free_base"]
                if free_base * price >= mi.min_notional:
                    ex.market_sell_base(cfg.symbol, free_base)
                    sold = free_base
            except Exception as exc:  # noqa: BLE001
                log.exception("No se pudo vender el base a mercado: %s", exc)

        state.mark_halted(decision.reason)
        save_state(cfg.secrets.state_dir, state)
        notifier.send(
            "🛑 <b>Bot PARADO</b>\n"
            f"Motivo: {decision.reason}\n"
            f"Órdenes canceladas: {canceled}\n"
            f"Base vendido a mercado: {sold:.8f}\n"
            f"Equity: {equity:.2f} {mi.quote}\n"
            f"Reanudar: revisar mercado y ejecutar {init_cmd}"
        )
        return 3

    # --- Bifurcación por estrategia -------------------------------
    if cfg.strategy == "trend":
        return _tick_trend(
            cfg, ex, mi, state, notifier, equity=equity, price=price, bal=bal
        )

    # --- Compounding -------------------------------------------------
    order_value = _apply_compounding(cfg, state, equity, mi.min_notional)
    state.order_value_quote = order_value

    # --- Reconciliación del grid --------------------------------
    res = reconcile(
        ex,
        symbol=cfg.symbol,
        grid_id=cfg.grid_id,
        lower=cfg.grid.lower,
        upper=cfg.grid.upper,
        n_levels=cfg.grid.n_levels,
        spacing=cfg.grid.spacing,
        dead_band_pct=cfg.grid.dead_band_pct,
        max_orders_per_side=cfg.grid.max_orders_per_side,
        order_value_quote=order_value,
        price=price,
        equity_quote=equity,
        balances=bal,
        market=mi,
        max_position_pct=cfg.sizing.max_position_pct,
    )
    log.info("Reconcile: %s", res.summary())

    # --- Contabilidad de trades nuevos --------------------------
    trades_summary = TradeSummary()
    try:
        trades = ex.recent_trades(cfg.symbol, state.last_trade_ts or None)
        trades_summary = summarize_new_trades(
            trades, state.last_trade_ts, quote=mi.quote, base=mi.base, price=price
        )
        state.fills_total += trades_summary.n_fills
        state.cum_fees_quote += trades_summary.fees_quote
        state.last_trade_ts = trades_summary.newest_ts
    except Exception as exc:  # noqa: BLE001 - la contabilidad no debe tumbar el tick
        log.warning("No se pudo actualizar la contabilidad de trades: %s", exc)
    n_fills = trades_summary.n_fills

    # --- Notificaciones ----------------------------------------
    heartbeat_due = _due(state.last_heartbeat_iso, cfg.runtime.heartbeat_hours / 24.0)
    notify = res.changed or bool(n_fills) or heartbeat_due
    if heartbeat_due:
        state.last_heartbeat_iso = _now().isoformat(timespec="seconds")

    # --- Persistir estado (una sola escritura) -------------------
    state.touch_run()
    save_state(cfg.secrets.state_dir, state)
    equitylog.append(
        cfg.secrets.state_dir,
        equity=equity,
        price=price,
        fills=state.fills_total,
        fees=state.cum_fees_quote,
    )

    if notify:
        notifier.send(
            _build_report(
                cfg, mi, state, res, trades_summary,
                equity=equity, price=price, order_value=order_value, ex=ex,
            )
        )

    return 0


def _build_report(
    cfg: Config,
    mi,
    state: BotState,
    res,
    ts: TradeSummary,
    *,
    equity: float,
    price: float,
    order_value: float,
    ex: Exchange,
) -> str:
    """Compone el mensaje de Telegram. La primera línea dice de qué tipo es:

      🟢 OPERACIÓN       -> el bot compró y/o vendió de verdad en el mercado
      🔧 ajuste del grid -> solo recolocó/canceló órdenes límite, sin ejecutar nada
      📊 resumen         -> heartbeat informativo, no ha pasado nada
    """
    q = mi.quote
    pnl = equity - state.start_equity if state.start_equity else 0.0
    pct = (pnl / state.start_equity * 100.0) if state.start_equity else 0.0

    lines: list[str] = []
    if ts.n_fills:
        lines.append(f"🟢 <b>{cfg.symbol} · OPERACIÓN</b>")
        if ts.n_buys:
            extra = f" (última @ {ts.last_buy_price:.0f})" if ts.last_buy_price else ""
            lines.append(f"🟩 COMPRÓ {ts.n_buys}× · {ts.buy_quote:.2f} {q}{extra}")
        if ts.n_sells:
            extra = f" (última @ {ts.last_sell_price:.0f})" if ts.last_sell_price else ""
            lines.append(f"🟥 VENDIÓ {ts.n_sells}× · {ts.sell_quote:.2f} {q}{extra}")
    elif res.changed:
        lines.append(f"🔧 <b>{cfg.symbol} · ajuste del grid</b>")
        lines.append(
            f"Órdenes recolocadas: +{res.placed_buys} compra / +{res.placed_sells} venta"
            f" · canceladas {res.canceled}"
        )
        lines.append("Sin compras ni ventas ejecutadas.")
    else:
        lines.append(f"📊 <b>{cfg.symbol} · resumen periódico</b>")
        lines.append("Sin operaciones desde el último aviso.")

    in_range = cfg.grid.lower < price < cfg.grid.upper
    rango = f"{cfg.grid.lower:.0f}–{cfg.grid.upper:.0f}"
    lines.append("———")
    lines.append(f"Equity: {equity:.2f} {q}  ·  PnL total {pnl:+.2f} ({pct:+.2f}%)")

    var = equitylog.variations(cfg.secrets.state_dir, equity)
    if var["day"] is not None:
        wk = f"{var['week']:+.2f}" if var["week"] is not None else "—"
        wk_lbl = "Semana (desde inicio)" if var["week_since_start"] else "Semana (~7d)"
        lines.append(f"Día (~24h): {var['day']:+.2f} {q}  ·  {wk_lbl}: {wk} {q}")
    lines.append(
        f"Precio: {price:.6g} {q}  ({'en rango' if in_range else '⚠️ FUERA DE RANGO'} {rango})"
    )
    try:
        live = ex.grid_orders(cfg.symbol, cfg.grid_id)
        nb = sum(1 for o in live if o.side == "buy")
        nsx = sum(1 for o in live if o.side == "sell")
        lines.append(f"Órdenes activas: {nb} compra / {nsx} venta")
    except Exception:  # noqa: BLE001 - el conteo es cosmético
        pass
    lines.append(
        f"Acumulado: {state.fills_total} fills · comisiones {state.cum_fees_quote:.2f} {q}"
    )
    lines.append(f"Valor/orden: {order_value:.2f} {q}")
    return "\n".join(lines)


# ===================================================================== #
#  Estrategia: seguidor de tendencia
# ===================================================================== #
def _tick_trend(
    cfg: Config,
    ex: Exchange,
    mi,
    state: BotState,
    notifier: Notifier,
    *,
    equity: float,
    price: float,
    bal: dict,
) -> int:
    assert cfg.trend is not None
    tf_ms = _TF_MS[cfg.trend.timeframe]
    since = int(_now().timestamp() * 1000) - (cfg.trend.lookback_bars + 3) * tf_ms
    candles = ex.ohlcv(cfg.symbol, cfg.trend.timeframe, since, cfg.trend.lookback_bars + 5)
    closes = [c[4] for c in candles[:-1]]  # descarta la vela aún en curso

    prev_entry = state.entry_price

    # Recupera máximos que el bot no vio por no ejecutarse (Mac dormido, cortes):
    # el trailing stop debe medirse desde el máximo REAL desde la entrada, no
    # solo desde los precios que llegamos a muestrear.
    if state.in_position and state.position_since_iso:
        try:
            since_ms = int(datetime.fromisoformat(state.position_since_iso).timestamp() * 1000)
            missed_high = trend.high_since(candles, since_ms)
            if missed_high > state.high_water_price:
                log.info(
                    "High water actualizado con velas: %.0f -> %.0f",
                    state.high_water_price, missed_high,
                )
                state.high_water_price = missed_high
        except ValueError as exc:
            log.warning("position_since_iso ilegible (%r): %s", state.position_since_iso, exc)

    sig = trend.evaluate(
        closes=closes,
        price=price,
        in_position=state.in_position,
        high_water=state.high_water_price,
        ema_fast_period=cfg.trend.ema_fast,
        ema_slow_period=cfg.trend.ema_slow,
        trail_pct=cfg.trend.trail_pct,
        exit_on_cross=cfg.trend.exit_on_cross,
    )
    log.info("Trend: %s | %s", sig.action, sig.reason)

    res = reconcile_trend(
        ex, symbol=cfg.symbol, signal=sig, market=mi, balances=bal, price=price
    )
    log.info("Trend reconcile: %s", res.summary())

    if res.action == "bought":
        state.in_position = True
        state.entry_price = price
        state.high_water_price = price
        state.position_since_iso = _now().isoformat(timespec="seconds")
    elif res.action == "sold":
        state.in_position = False
        state.entry_price = 0.0
        state.high_water_price = 0.0
        state.position_since_iso = ""
    elif state.in_position:
        state.high_water_price = max(state.high_water_price, price)

    trades_summary = TradeSummary()
    try:
        trades = ex.recent_trades(cfg.symbol, state.last_trade_ts or None)
        trades_summary = summarize_new_trades(
            trades, state.last_trade_ts, quote=mi.quote, base=mi.base, price=price
        )
        state.fills_total += trades_summary.n_fills
        state.cum_fees_quote += trades_summary.fees_quote
        state.last_trade_ts = trades_summary.newest_ts
    except Exception as exc:  # noqa: BLE001
        log.warning("No se pudo actualizar la contabilidad de trades: %s", exc)

    heartbeat_due = _due(state.last_heartbeat_iso, cfg.runtime.heartbeat_hours / 24.0)
    notify = res.changed or heartbeat_due
    if heartbeat_due:
        state.last_heartbeat_iso = _now().isoformat(timespec="seconds")

    state.touch_run()
    save_state(cfg.secrets.state_dir, state)
    equitylog.append(
        cfg.secrets.state_dir,
        equity=equity,
        price=price,
        fills=state.fills_total,
        fees=state.cum_fees_quote,
    )

    if notify:
        notifier.send(
            _build_report_trend(
                cfg, mi, state, sig, res, equity=equity, price=price, prev_entry=prev_entry
            )
        )
    return 0


def _build_report_trend(
    cfg: Config,
    mi,
    state: BotState,
    sig,
    res,
    *,
    equity: float,
    price: float,
    prev_entry: float,
) -> str:
    """Mensaje de Telegram para la estrategia trend. Primera línea = qué pasó:

      🟢 ENTRÓ    -> compró todo, ahora en BTC
      🔴 SALIÓ     -> vendió todo, ahora en USDT (con % de la operación)
      📊 resumen   -> heartbeat: en qué lado estás y dónde tienes el stop
    """
    q, base = mi.quote, mi.base
    pnl = equity - state.start_equity if state.start_equity else 0.0
    pct = (pnl / state.start_equity * 100.0) if state.start_equity else 0.0
    lines: list[str] = []

    if res.action == "bought":
        lines.append(f"🟢 <b>{cfg.symbol} · ENTRÓ a {base}</b>")
        lines.append(f"Comprado @ {price:.0f} {q} con ~{res.quote_delta:.2f} {q}")
        lines.append(_esc(sig.reason))
    elif res.action == "sold":
        lines.append(f"🔴 <b>{cfg.symbol} · SALIÓ a {q}</b>")
        if prev_entry:
            g = (price / prev_entry - 1.0) * 100.0
            lines.append(f"Vendido @ {price:.0f} · entrada {prev_entry:.0f} → <b>{g:+.1f}%</b>")
        lines.append(_esc(sig.reason))
    elif state.in_position:
        hw = state.high_water_price or price
        stop = hw * (1.0 - cfg.trend.trail_pct)
        from_hw = (price / hw - 1.0) * 100.0
        to_stop = (stop / price - 1.0) * 100.0
        op_pct = (price / state.entry_price - 1.0) * 100.0 if state.entry_price else 0.0
        lines.append(f"📊 <b>{cfg.symbol} · EN {base}</b>  (operación {op_pct:+.1f}%)")
        lines.append(
            f"Entrada {state.entry_price:.0f} · máx {hw:.0f} ({from_hw:+.1f}%) · "
            f"stop {stop:.0f} ({to_stop:+.1f}%)"
        )
    else:
        lines.append(f"📊 <b>{cfg.symbol} · EN {q}</b>  (fuera de mercado)")
        lines.append(_esc(sig.reason))

    lines.append("———")
    lines.append(f"Equity: {equity:.2f} {q}  ·  PnL total {pnl:+.2f} ({pct:+.2f}%)")
    var = equitylog.variations(cfg.secrets.state_dir, equity)
    if var["day"] is not None:
        wk = f"{var['week']:+.2f}" if var["week"] is not None else "—"
        wk_lbl = "Semana (desde inicio)" if var["week_since_start"] else "Semana (~7d)"
        lines.append(f"Día (~24h): {var['day']:+.2f} {q}  ·  {wk_lbl}: {wk} {q}")
    txt = "alcista ↑" if sig.uptrend else "bajista ↓"
    lines.append(
        f"Precio: {price:.0f} {q}  ·  EMA{cfg.trend.ema_fast} {sig.ema_fast:.0f} / "
        f"EMA{cfg.trend.ema_slow} {sig.ema_slow:.0f}  ({txt})"
    )
    lines.append(
        f"Acumulado: {state.fills_total} operaciones · comisiones {state.cum_fees_quote:.2f} {q}"
    )
    return "\n".join(lines)


def main() -> int:
    try:
        return run_tick()
    except ValueError as exc:  # configuración inválida
        log.error("Configuración: %s", exc)
        return 2
    except TRANSIENT_EXCEPTIONS as exc:
        log.warning(
            "Fallo temporal de conexión o timeout con Binance tras reintentos: %s. "
            "Se reintentará en el próximo tick.",
            exc,
        )
        return 1
    except Exception as exc:  # noqa: BLE001
        log.exception("Error inesperado en el tick: %s", exc)
        try:
            cfg = load_config()
            Notifier(
                cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id
            ).send(f"❗️ Error inesperado en el grid bot: {exc}")
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
