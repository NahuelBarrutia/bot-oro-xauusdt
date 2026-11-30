"""
Bot principal: DailyHigh_SAR_Breakout en Binance Futures (XAUUSDT perpetuo).

Diferencia clave vs Bybit:
  - El SL (STOP_MARKET) se coloca DESPUES del fill de la orden limite,
    no adjunto a ella. Binance no soporta bracket orders en un solo call.

Uso:
  python main.py             # loop continuo
  python main.py --once      # una iteracion (testing)
  python main.py --dry-run   # sin ordenes reales
"""

import sys
import time
import argparse
from datetime import datetime, timezone

import pandas as pd
from binance.exceptions import BinanceAPIException

import config
import state as st
import strategy
import execution as ex
import logger


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def today_str() -> str:
    return utc_now().strftime("%Y-%m-%d")


# ── Ciclo principal ────────────────────────────────────────────────────────────

def iterate(state: dict, new_h1: bool = True) -> dict:
    """
    new_h1=True  → vela H1 nueva cerrada: incrementa barras, evalua señal
    new_h1=False → chequeo rapido (cada POLL_INTERVAL seg): solo fills y posicion
    """
    now_str = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    stats   = logger.get_running_stats()

    if new_h1:
        print(f"\n{'='*60}")
        print(f"  Iteracion H1  {now_str}")
    else:
        print(f"\n  -- Chequeo  {now_str}")

    print(f"  Estado:    {state['phase']}  |  Capital: ${state['capital']:,.2f}")
    print(f"  PnL hoy:   ${state['daily_pnl']:+.2f}  (fecha={state['daily_date']})")
    if stats["n"] > 0:
        racha = f"{stats['streak']}{stats['streak_type']}"
        print(f"  Trades:    {stats['n']} total  |  WR: {stats['wr']:.1f}%  "
              f"|  R avg: {stats['r_avg']:+.3f}  |  Racha: {racha}")

    # ── Reset diario (solo en H1 para no spamear) ────────────────────────────
    if new_h1:
        today = today_str()
        if state["daily_date"] != today:
            state["daily_pnl"]  = 0.0
            state["daily_date"] = today
            print(f"  [DIARIO] Nuevo dia {today} — PnL reseteado.")
            st.save(state)

    # ── Obtener velas ─────────────────────────────────────────────────────────
    limit = max(config.DAILY_BARS + config.SAR_CONFIRM + 10, 60)
    try:
        candles = ex.get_h1_candles(limit=limit)
    except Exception as e:
        print(f"  [WARN] Error obteniendo velas: {e}")
        return state

    if len(candles) < config.DAILY_BARS + config.SAR_CONFIRM + 5:
        print(f"  [WARN] Pocas velas: {len(candles)}. Esperando mas datos.")
        return state

    df         = pd.DataFrame(candles)
    last_close = float(df["close"].iloc[-1])
    last_low   = float(df["low"].iloc[-1])
    print(f"  Ultima vela: close={last_close:.2f}  low={last_low:.2f}")

    # ── OPEN: verificar SL tocado o time exit ─────────────────────────────────
    if state["phase"] == "open":
        if new_h1:
            state["bars_held"] += 1
        print(f"  [OPEN] bars_held={state['bars_held']}/{config.HOLD_BARS}  "
              f"entry={state['entry_price']:.2f}  sl={state['sl_price']:.2f}")

        # Auto-recuperacion: si el SL no quedo confirmado (crash previo en
        # place_sl_order), reintentar/adoptar el SL existente antes de seguir.
        if not state["sl_order_id"] and not config.DRY_RUN:
            print(f"  [WARN] sl_order_id vacio en estado open — reintentando")
            sl_order_id = ex.place_sl_order(state["sl_price"], state["entry_qty"])
            state["sl_order_id"] = sl_order_id or ""
            st.save(state)

            # Si sigue sin SL despues de los reintentos, cerrar la posicion
            # de inmediato — nunca correr una posicion naked sin stop.
            if not state["sl_order_id"]:
                print(f"  [EMERGENCY] SL no confirmado tras reintentos — cerrando posicion")
                ex.cancel_all_open_orders()   # limpiar SL huerfanos antes de cerrar
                ex.close_position_market(state["entry_qty"])
                time.sleep(2)
                exit_price = ex.get_last_trade_price() or state["sl_price"]
                pnl = _compute_pnl(state, exit_price)
                state["daily_pnl"] += pnl
                state["capital"]   += pnl
                logger.log_trade(
                    entry       = state["entry_price"],
                    sl          = state["sl_price"],
                    exit_price  = exit_price,
                    exit_reason = "EMERGENCY",
                    bars_held   = state["bars_held"],
                    pnl_usd     = pnl,
                    capital     = state["capital"],
                    order_id    = state["pending_order_id"],
                )
                state = st.reset_to_idle(state)
                st.save(state)
                return state

        pos = ex.get_open_position()

        # Posicion SHORT: no es nuestra (esta estrategia solo va long). La abrio
        # un stop huerfano al dispararse sin posicion. Liquidarla ya: si se la
        # trata como el long propio, el cierre se rechaza con -2022 y corre sin
        # control indefinidamente (paso el 19/8 con bars_held=42/9).
        if pos is not None and float(pos["positionAmt"]) < 0:
            print(f"  [EMERGENCY] Posicion SHORT detectada (amt={pos['positionAmt']}) — "
                  f"no pertenece a la estrategia, liquidando y reseteando")
            ex.cancel_all_open_orders()
            ex.close_position_market(0.0)   # lee lado y tamaño reales
            time.sleep(3)
            state = st.reset_to_idle(state)
            st.save(state)
            return state

        if pos is None:
            # SL fue tocado — limpiar ordenes huerfanas (el SL algo puede seguir
            # vivo tras el cierre y disparar durante un trade futuro)
            ex.cancel_all_open_orders()
            # Intentar obtener precio real de ejecucion para PnL preciso
            real_price = None
            if not config.DRY_RUN:
                real_price = (ex.get_filled_entry(state["sl_order_id"])
                              or ex.get_last_trade_price())
            exit_price = real_price or state["sl_price"]
            pnl = _compute_pnl(state, exit_price)
            state["daily_pnl"] += pnl
            state["capital"]   += pnl
            logger.log_trade(
                entry       = state["entry_price"],
                sl          = state["sl_price"],
                exit_price  = exit_price,
                exit_reason = "SL",
                bars_held   = state["bars_held"],
                pnl_usd     = pnl,
                capital     = state["capital"],
                order_id    = state["pending_order_id"],
            )
            state = st.reset_to_idle(state)
            st.save(state)
            return state

        if new_h1 and state["bars_held"] >= config.HOLD_BARS:
            # Time exit: cancelar todas las ordenes abiertas, luego cerrar con market
            ex.cancel_all_open_orders()
            ex.close_position_market(state["entry_qty"])
            time.sleep(2)

            # Verificar que la posicion realmente cerro (Binance puede tardar en reflejarlo)
            if not config.DRY_RUN:
                for _wait in (3, 5, 10):
                    if ex.get_open_position() is None:
                        break
                    print(f"  [WARN] TIME exit: posicion aun visible, esperando {_wait}s...")
                    time.sleep(_wait)
                else:
                    print(f"  [WARN] TIME exit: posicion sigue abierta tras reintentos — reintentando H1")
                    if state["bars_held"] >= config.HOLD_BARS + 6:
                        print(f"  [ALERT] El cierre viene fallando hace "
                              f"{state['bars_held'] - config.HOLD_BARS} barras "
                              f"(bars_held={state['bars_held']}). Revisar la posicion "
                              f"a mano en Binance — puede estar desincronizada.")
                    return state

            real_price = ex.get_last_trade_price() if not config.DRY_RUN else None
            exit_price = real_price or last_close
            pnl = _compute_pnl(state, exit_price)
            state["daily_pnl"] += pnl
            state["capital"]   += pnl
            logger.log_trade(
                entry       = state["entry_price"],
                sl          = state["sl_price"],
                exit_price  = exit_price,
                exit_reason = "TIME",
                bars_held   = state["bars_held"],
                pnl_usd     = pnl,
                capital     = state["capital"],
                order_id    = state["pending_order_id"],
            )
            state = st.reset_to_idle(state)
            st.save(state)
            return state

        st.save(state)   # persistir bars_held
        return state

    # ── PENDING: verificar fill o expiracion ──────────────────────────────────
    if state["phase"] == "pending":
        if new_h1:
            state["pending_bars"] += 1
        order_id = state["pending_order_id"]
        print(f"  [PENDING] bars={state['pending_bars']}/{config.PENDING_BARS}  "
              f"precio={state['pending_price']:.2f}  order_id={order_id}")

        status = ex.get_order_status(order_id)
        print(f"  [PENDING] Status Binance: {status}")

        # La posicion del exchange manda: es la prueba de que hubo fill
        pos = None if config.DRY_RUN else ex.get_open_position()

        if pos is not None and float(pos["positionAmt"]) > 0:
            filled_entry = ((ex.get_filled_entry(order_id) if status == "FILLED" else None)
                            or float(pos["entryPrice"]))
            state["entry_price"]    = filled_entry
            state["entry_qty"]      = abs(float(pos["positionAmt"]))
            state["bars_held"]      = 0
            state["entry_bar_time"] = candles[-1]["time"]
            state["phase"]          = "open"
            state["sl_order_id"]    = ""
            st.save(state)   # guardar "open" YA, antes de intentar el SL

            # sl_dist real post-fill: el fill puede ser mejor que limit_price,
            # achicando la distancia al SL. Si queda por debajo del minimo,
            # ajustar SL a filled_entry - MIN_SL_DIST para evitar -2021.
            real_sl_dist = filled_entry - state["sl_price"]
            if real_sl_dist < config.MIN_SL_DIST:
                adjusted_sl = round(filled_entry - config.MIN_SL_DIST, 2)
                print(f"  [FILL] sl_dist real={real_sl_dist:.2f} < min={config.MIN_SL_DIST} "
                      f"— ajustando SL {state['sl_price']:.2f} -> {adjusted_sl:.2f}")
                state["sl_price"] = adjusted_sl
                st.save(state)

            print(f"  [FILL] Orden llenada a {filled_entry:.2f}  sl={state['sl_price']:.2f}  "
                  f"sl_dist={filled_entry - state['sl_price']:.2f}")

            # Colocar SL inmediatamente (con retry + deteccion de duplicados)
            sl_order_id = ex.place_sl_order(state["sl_price"], state["entry_qty"])
            state["sl_order_id"] = sl_order_id or ""
            st.save(state)

            # Si el SL no se pudo colocar tras el fill, cerrar ahora mismo
            if not state["sl_order_id"] and not config.DRY_RUN:
                print(f"  [EMERGENCY] SL fallo inmediatamente tras fill — cerrando")
                ex.cancel_all_open_orders()
                ex.close_position_market(state["entry_qty"])
                time.sleep(2)
                exit_price = ex.get_last_trade_price() or state["sl_price"]
                pnl = _compute_pnl(state, exit_price)
                state["daily_pnl"] += pnl
                state["capital"]   += pnl
                logger.log_trade(
                    entry       = state["entry_price"],
                    sl          = state["sl_price"],
                    exit_price  = exit_price,
                    exit_reason = "EMERGENCY",
                    bars_held   = state["bars_held"],
                    pnl_usd     = pnl,
                    capital     = state["capital"],
                    order_id    = state["pending_order_id"],
                )
                state = st.reset_to_idle(state)
                st.save(state)
                return state

            # SL ya colocado: eliminar cualquier otra entrada que siga viva
            # (incluido el resto de un fill parcial)
            ex.cancel_entry_orders()

        elif (status in ("CANCELED", "REJECTED", "EXPIRED")
              or (new_h1 and state["pending_bars"] >= config.PENDING_BARS)):
            # Resetear SOLO con la cancelacion confirmada: una orden viva sin
            # seguimiento puede disparar despues y dejar una posicion sin SL
            if not ex.cancel_entry_orders():
                print(f"  [WARN] No se confirmo la cancelacion — se mantiene pending")
                st.save(state)
                return state
            # El fill pudo ocurrir mientras se cancelaba: lo toma el proximo chequeo
            # (un SHORT no es nuestro: se resetea y lo liquida el chequeo de idle)
            late = None if config.DRY_RUN else ex.get_open_position()
            if late is not None and float(late["positionAmt"]) > 0:
                st.save(state)
                return state
            print(f"  [EXPIRE] Orden descartada (status={status}, "
                  f"barras={state['pending_bars']})")
            state = st.reset_to_idle(state)

        st.save(state)   # persistir pending_bars
        return state

    # ── IDLE: chequeo defensivo — el estado local pudo perderse en un redeploy
    # o un timeout -1007 en place_limit_buy dejo una orden abierta sin state.
    if not config.DRY_RUN:
        pos = ex.get_open_position()
        if pos is not None and float(pos["positionAmt"]) < 0:
            # Short huerfano encontrado estando idle: liquidarlo, no adoptarlo
            print(f"  [EMERGENCY] Posicion SHORT en estado idle (amt={pos['positionAmt']}) — "
                  f"liquidando")
            ex.cancel_all_open_orders()
            ex.close_position_market(0.0)
            time.sleep(3)
            return state

        if pos is not None:
            qty = abs(float(pos["positionAmt"]))
            sl_order = ex.get_open_sl_order()
            # stop_price_of/order_id_of manejan ordenes regulares Y algo
            # (las algo tienen algoId/triggerPrice — ["orderId"] tira KeyError)
            sl_price = ex.stop_price_of(sl_order) or last_low
            # Un SELL STOP >= entry es basura de un trade anterior (este bot
            # nunca mueve el SL por encima del entry) — no adoptarlo como SL
            entry_px = float(pos["entryPrice"])
            if sl_price >= entry_px:
                sl_price = min(last_low, entry_px - config.MIN_SL_DIST)
                sl_order = None
            print(f"  [WARN] Posicion abierta en Binance sin estado local — adoptando "
                  f"(entry={pos['entryPrice']}  qty={qty}  sl={sl_price})")
            state["phase"]          = "open"
            state["entry_price"]    = float(pos["entryPrice"])
            state["entry_qty"]      = qty
            state["sl_price"]       = sl_price
            state["sl_order_id"]    = ex.order_id_of(sl_order)
            state["bars_held"]      = 0
            st.save(state)
            # Sin SL vivo: colocarlo ya, no en el proximo chequeo
            if not state["sl_order_id"]:
                state["sl_order_id"] = ex.place_sl_order(sl_price, qty) or ""
                st.save(state)
            ex.cancel_entry_orders()
            return state

        # En idle no deberia existir ninguna entrada pendiente. Las huerfanas se
        # cancelan (no se adoptan: su tamaño se calculo para otro SL)
        if ex.get_open_entry_orders():
            print(f"  [WARN] Ordenes de entrada huerfanas — cancelando")
            if not ex.cancel_entry_orders():
                return state

    # ── IDLE: evaluar señal (solo en cierre de H1) ───────────────────────────
    if not new_h1:
        return state

    # Daily stop y capital agotado bloquean SOLO entradas nuevas. Antes este
    # check estaba al inicio de iterate() y hacia return: si habia una posicion
    # abierta al alcanzar el stop diario, quedaba sin gestion (ni SL-check ni
    # time exit) el resto del dia.
    if state["daily_pnl"] <= -config.DAILY_STOP_USD:
        print(f"  [STOP] Daily stop alcanzado (${state['daily_pnl']:+.2f}). Sin entradas nuevas hoy.")
        return state

    if state["capital"] <= 0:
        print(f"  [FATAL] Capital agotado (${state['capital']:,.2f}) — sin entradas nuevas. "
              f"Revisar trades.csv y resetear estado.")
        return state

    sig = strategy.evaluate(df)
    print(f"  [SIGNAL] {sig['reason']}")

    if not sig["signal"]:
        return state

    limit_price = sig["limit_price"]
    sl_price    = last_low

    if sl_price >= limit_price:
        print(f"  [SKIP] SL degenerado: sl={sl_price:.2f} >= limit={limit_price:.2f}")
        return state

    if (limit_price - sl_price) < config.MIN_SL_DIST:
        print(f"  [SKIP] SL demasiado cerca: dist={limit_price - sl_price:.2f} < "
              f"min={config.MIN_SL_DIST:.1f}  (sl={sl_price:.2f}  limit={limit_price:.2f})")
        return state

    risk_usd = state["capital"] * config.RISK_PCT
    qty      = ex.calc_qty(limit_price, sl_price, risk_usd, state["capital"], config.LEVERAGE)

    if qty <= 0:
        print(f"  [SKIP] qty calculada = 0")
        return state

    print(f"  [ORDER] LIMIT BUY  limit={limit_price:.2f}  sl={sl_price:.2f}  "
          f"qty={qty}  risk=${risk_usd:.2f}")

    order_id = ex.place_limit_buy(limit_price, qty)
    if order_id is None and not config.DRY_RUN:
        print(f"  [WARN] No se obtuvo order_id")
        return state

    state["phase"]             = "pending"
    state["pending_price"]     = limit_price
    state["pending_order_id"]  = order_id or ""
    state["pending_bars"]      = 0
    state["sl_price"]          = sl_price
    state["sl_order_id"]       = ""
    state["entry_qty"]         = qty
    st.save(state)

    return state


def _compute_pnl(state: dict, exit_price: float) -> float:
    """
    PnL real tal como lo liquida Binance: precio x qty, sin multiplicar
    de nuevo por leverage (el leverage ya esta reflejado en el margen
    usado para abrir la posicion, no en el PnL por unidad).
    """
    entry = state["entry_price"]
    qty   = state["entry_qty"]
    gross = (exit_price - entry) * qty
    comm  = (entry + exit_price) * qty * config.COMMISSION_PCT
    return round(gross - comm, 2)


# ── Punto de entrada ──────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="DailyHigh_SAR_Breakout — Binance Futures")
    parser.add_argument("--once",    action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.dry_run:
        config.DRY_RUN = True

    env = "TESTNET" if config.TESTNET else "MAINNET"
    print("DailyHigh_SAR_Breakout Bot — Binance Futures")
    print(f"  Symbol:    {config.SYMBOL}")
    print(f"  Exchange:  Binance Futures {env}")
    print(f"  Leverage:  {config.LEVERAGE}x")
    print(f"  Capital:   ${config.CAPITAL_USD:,.2f}")
    print(f"  Risk/trade:{config.RISK_PCT*100:.0f}%")
    print(f"  Daily stop:${config.DAILY_STOP_USD:,.0f}")
    print(f"  DRY_RUN:   {config.DRY_RUN}")

    if not config.API_KEY:
        print("\n[ERROR] Keys no configuradas.")
        print("  Setear: BINANCE_API_KEY y BINANCE_API_SECRET (o API_KEY / SECRET_KEY)")
        if not config.DRY_RUN:
            sys.exit(1)

    print("\nInicializando cliente Binance...")
    ex.init_client()
    ex.set_leverage()

    state = st.load()
    print(f"Estado cargado: phase={state['phase']}  capital=${state['capital']:,.2f}")

    if args.once:
        state = iterate(state)
        logger.print_summary()
        return

    print(f"\nEntrando al loop (poll cada {config.POLL_INTERVAL}s, "
          f"{config.POLL_INTERVAL_PENDING}s con orden pendiente). Ctrl+C para detener.\n")
    # Inicializar con la H1 actual para que el primer poll no cuente como vela nueva
    try:
        _init = ex.get_h1_candles(limit=2)
        last_h1_time: int = _init[-1]["time"] if _init else 0
    except Exception:
        last_h1_time: int = 0

    while True:
        try:
            # Detectar si cerro una nueva vela H1
            try:
                candles_peek = ex.get_h1_candles(limit=2)
                current_h1_time = candles_peek[-1]["time"] if candles_peek else 0
            except Exception:
                current_h1_time = last_h1_time

            new_h1 = current_h1_time != last_h1_time
            if new_h1:
                last_h1_time = current_h1_time

            state = iterate(state, new_h1=new_h1)

        except KeyboardInterrupt:
            print("\nBot detenido.")
            logger.print_summary()
            break
        except BinanceAPIException as e:
            # Errores de API (ej. -1007 timeout del testnet): transitorios y ya
            # reintentados en la capa de ejecucion — una linea, sin traceback.
            print(f"\n[WARN] Iteracion abortada por error de API: {e}. "
                  f"Se reintenta en el proximo chequeo.")
        except Exception as e:
            print(f"\n[ERROR] Iteracion fallida: {e}")
            import traceback
            traceback.print_exc()

        # Poll adaptativo: con una orden esperando fill se chequea mas seguido,
        # porque entre el fill y la colocacion del SL la posicion corre sin stop.
        sin_sl = state["phase"] == "open" and not state["sl_order_id"]
        wait = (config.POLL_INTERVAL_PENDING if state["phase"] == "pending" or sin_sl
                else config.POLL_INTERVAL)
        print(f"\n  Proximo chequeo en {wait}s...")
        time.sleep(wait)


if __name__ == "__main__":
    main()
