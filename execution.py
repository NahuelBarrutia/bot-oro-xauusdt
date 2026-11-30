"""
Capa de ejecucion sobre Binance Futures (python-binance).

Responsabilidades:
  - Conectar a Binance Futures (testnet o mainnet)
  - Obtener klines H1, balance, posicion abierta
  - Colocar orden limite BUY
  - Colocar STOP_MARKET (SL) despues del fill
  - Cancelar ordenes
  - Cerrar posicion con market

Flujo de SL en Binance (diferente a Bybit):
  - Binance no permite adjuntar SL a la orden limite en un solo call.
  - Se coloca el SL (STOP_MARKET) una vez que la orden limite fue llenada.
  - main.py llama a place_sl_order() inmediatamente despues de detectar el fill.
"""

import time
import math
from binance.client import Client
from binance.exceptions import BinanceAPIException

import config
from config import SYMBOL, INTERVAL, LEVERAGE, TESTNET, API_KEY, API_SECRET


# ── Cliente ───────────────────────────────────────────────────────────────────

_client: Client | None = None


def init_client() -> None:
    global _client
    _client = Client(API_KEY, API_SECRET, testnet=TESTNET)
    env = "TESTNET" if TESTNET else "MAINNET"
    print(f"  [OK] Binance Futures {env} conectado")


def client() -> Client:
    if _client is None:
        raise RuntimeError("Cliente no inicializado. Llamar init_client() primero.")
    return _client


# ── Info del instrumento ──────────────────────────────────────────────────────

_info: dict | None = None


def get_instrument_info() -> dict:
    global _info
    if _info is not None:
        return _info
    resp = client().futures_exchange_info()
    sym  = next((s for s in resp["symbols"] if s["symbol"] == SYMBOL), None)
    if sym is None:
        raise RuntimeError(f"{SYMBOL} no encontrado en Binance Futures")
    _info = sym
    return _info


def price_tick() -> float:
    f = next(f for f in get_instrument_info()["filters"] if f["filterType"] == "PRICE_FILTER")
    return float(f["tickSize"])


def qty_step() -> float:
    f = next(f for f in get_instrument_info()["filters"] if f["filterType"] == "LOT_SIZE")
    return float(f["stepSize"])


def min_qty() -> float:
    f = next(f for f in get_instrument_info()["filters"] if f["filterType"] == "LOT_SIZE")
    return float(f["minQty"])


def round_price(p: float) -> float:
    tick = price_tick()
    return round(round(p / tick) * tick, 8)


def round_qty(q: float) -> float:
    step = qty_step()
    floored = math.floor(q / step) * step
    return round(max(floored, min_qty()), 8)


def _fmt_price(p: float) -> str:
    tick = price_tick()
    decimals = max(0, -int(math.floor(math.log10(tick)))) if tick < 1 else 0
    return f"{round_price(p):.{decimals}f}"


def _fmt_qty(q: float) -> str:
    step = qty_step()
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return f"{round_qty(q):.{decimals}f}"


# ── Klines ────────────────────────────────────────────────────────────────────

def get_h1_candles(limit: int = 60) -> list[dict]:
    """
    Obtiene las ultimas `limit` velas H1 cerradas desde Binance Futures.
    Retorna lista de dicts [{time, open, high, low, close, volume}] ASC.
    """
    raw = client().futures_klines(symbol=SYMBOL, interval=INTERVAL, limit=limit + 1)

    now_ms = int(time.time() * 1000)
    bars = []
    for row in raw:
        close_ms = int(row[6])   # Binance provee close_time directamente
        if close_ms < now_ms:
            bars.append({
                "time":   int(row[0]),
                "open":   float(row[1]),
                "high":   float(row[2]),
                "low":    float(row[3]),
                "close":  float(row[4]),
                "volume": float(row[5]),
            })

    return bars[-limit:]


# ── Balance y posicion ────────────────────────────────────────────────────────

def get_usdt_balance() -> float:
    for b in client().futures_account_balance():
        if b["asset"] == "USDT":
            return float(b["balance"])
    return 0.0


def get_open_position() -> dict | None:
    """
    Retorna la posicion abierta en SYMBOL o None si no hay.

    Reintenta timeouts transitorios (-1007 etc del testnet). Si todos los
    intentos fallan, RE-LANZA la excepcion en vez de devolver None: un None
    falso aca se interpreta como "el SL fue tocado" y registraria una salida
    fantasma con la posicion todavia abierta.
    """
    last_err: Exception | None = None
    for attempt, wait in ((1, 3), (2, 6), (3, 12), (4, 0)):
        try:
            for pos in client().futures_position_information(symbol=SYMBOL):
                if float(pos["positionAmt"]) != 0:
                    return pos
            return None
        except BinanceAPIException as e:
            last_err = e
            if wait:
                print(f"  [WARN] get_open_position intento {attempt}/4: {e} — reintentando en {wait}s")
                time.sleep(wait)

    # Fallback: positionRisk viene timeouteando en testnet — probar por
    # futures_account, que trae las posiciones no-cero por otro endpoint.
    try:
        acct = client().futures_account()
        for pos in acct.get("positions", []):
            if pos.get("symbol") == SYMBOL and float(pos.get("positionAmt", 0)) != 0:
                print(f"  [WARN] Posicion obtenida via fallback futures_account")
                return pos
        return None
    except BinanceAPIException as e:
        print(f"  [WARN] fallback futures_account tambien fallo: {e}")

    raise last_err


# ── Calcular qty ──────────────────────────────────────────────────────────────

def calc_qty(entry: float, sl: float, risk_usd: float, capital: float, leverage: float) -> float:
    """
    Qty por riesgo fijo, recortado al margen disponible.
    Si el riesgo objetivo (risk_usd) requeriria mas margen del que hay,
    se reduce el qty (y por lo tanto el riesgo real de esa trade) en vez
    de fallar la orden por -2019 Margin is insufficient.
    """
    # Con capital o riesgo no positivo NO se opera. Sin este guard, round_qty
    # eleva un qty negativo/cero al minimo del exchange (max(floored, min_qty))
    # y el bot sigue colocando ordenes aun con la cuenta fundida.
    if capital <= 0 or risk_usd <= 0:
        print(f"  [SKIP] capital no positivo (${capital:,.2f}) — no se opera")
        return 0.0

    sl_dist = abs(entry - sl)
    if sl_dist <= 0:
        return 0.0

    qty_risk = risk_usd / sl_dist

    max_notional = capital * leverage * config.MARGIN_BUFFER
    qty_margin   = max_notional / entry

    qty = min(qty_risk, qty_margin)
    if qty < qty_risk:
        print(f"  [WARN] qty recortado por margen: {qty_risk:.4f} -> {qty:.4f} "
              f"(riesgo real ${qty*sl_dist:.2f} en vez de ${risk_usd:.2f})")

    # Si el qty deseado ni llega al minimo del exchange, saltear el trade en
    # vez de redondearlo hacia ARRIBA (eso sobredimensionaria el riesgo).
    if qty < min_qty():
        print(f"  [SKIP] qty {qty:.4f} < minQty {min_qty()} — trade salteado")
        return 0.0

    return round_qty(qty)


# ── Ordenes ───────────────────────────────────────────────────────────────────

def order_id_of(o: dict | None) -> str:
    """
    ID de una orden, sea regular (orderId) o del engine algo (algoId).
    Binance testnet rutea algunos STOP_MARKET por el engine algo, cuyo dict
    NO tiene la clave orderId — acceder ["orderId"] directo tira KeyError.
    """
    if not o:
        return ""
    return str(o.get("orderId") or o.get("algoId") or "")


def stop_price_of(o: dict | None) -> float:
    """stopPrice de una orden regular o algo (que puede usar triggerPrice)."""
    if not o:
        return 0.0
    try:
        return float(o.get("stopPrice") or o.get("triggerPrice") or o.get("price") or 0)
    except (TypeError, ValueError):
        return 0.0


def set_leverage() -> None:
    if config.DRY_RUN:
        print(f"  [DRY] set_leverage {LEVERAGE}x")
        return
    try:
        client().futures_change_leverage(symbol=SYMBOL, leverage=LEVERAGE)
        print(f"  [OK] Leverage configurado: {LEVERAGE}x")
    except BinanceAPIException as e:
        if "No need to change leverage" in str(e):
            print(f"  [OK] Leverage ya era {LEVERAGE}x")
        else:
            print(f"  [WARN] set_leverage: {e}")


def _normalizar(o: dict, algo: bool) -> dict:
    """Unifica ordenes regulares y algo (algoId / triggerPrice / quantity)."""
    return {
        "orderId":   str(o.get("algoId") if algo else o.get("orderId")),
        "side":      o.get("side"),
        "type":      o.get("orderType") if algo else o.get("type"),
        "stopPrice": float((o.get("triggerPrice") if algo else o.get("stopPrice"))
                           or o.get("price") or 0),
        "origQty":   float((o.get("quantity") if algo else o.get("origQty")) or 0),
        "algo":      algo,
    }


def get_open_orders_all() -> list[dict]:
    """
    Ordenes abiertas del simbolo: regulares + condicionales (engine algo).
    Todo STOP_MARKET vive en el engine algo, que openOrders NO lista.
    Si la consulta falla LANZA: una lista vacia falsa haria duplicar ordenes.
    """
    regulares = client().futures_get_open_orders(symbol=SYMBOL)
    algo      = client().futures_get_open_orders(symbol=SYMBOL, conditional=True)
    return ([_normalizar(o, False) for o in regulares]
            + [_normalizar(o, True) for o in algo])


def get_open_entry_orders() -> list[dict]:
    """Ordenes BUY de entrada pendientes."""
    return [o for o in get_open_orders_all()
            if o["side"] == "BUY" and o["type"] in ("STOP_MARKET", "LIMIT")]


def get_open_limit_buy(price: float | None = None) -> dict | None:
    """
    Busca una orden BUY pendiente (STOP_MARKET o LIMIT) para SYMBOL.
    Si se pasa price, filtra por stopPrice exacto (tolerancia 0.01).
    """
    for o in get_open_entry_orders():
        if price is None or abs(o["stopPrice"] - price) < 0.01:
            return o
    return None


def place_limit_buy(limit_price: float, qty: float) -> str | None:
    """
    Coloca BUY STOP_MARKET al daily high (breakout entry).
    La orden espera a que el precio SUBA hasta limit_price para entrar,
    evitando el fill inmediato que ocurria con LIMIT BUY cuando el precio
    estaba por debajo del daily high.
    Retorna order_id o None si DRY_RUN o si fallo sin recuperacion.
    """
    lp = _fmt_price(limit_price)
    q  = _fmt_qty(qty)

    if config.DRY_RUN:
        fake_id = f"DRY-{int(time.time())}"
        print(f"  [DRY] STOP_MARKET BUY  qty={q}  stopPrice={lp}  -> id={fake_id}")
        return fake_id

    # Idempotencia previa: si ya existe una orden al mismo precio, reutilizarla
    existing = get_open_limit_buy(limit_price)
    if existing is not None:
        order_id = order_id_of(existing)
        print(f"  [ORDER] BUY STOP ya existe  stopPrice={lp}  id={order_id}  (reutilizado)")
        return order_id

    try:
        resp = client().futures_create_order(
            symbol    = SYMBOL,
            side      = "BUY",
            type      = "STOP_MARKET",
            stopPrice = lp,
            quantity  = q,
        )
        order_id = order_id_of(resp)
        if not order_id:
            raise KeyError(f"orderId/algoId ausente en resp: {resp}")
        print(f"  [ORDER] STOP_MARKET BUY  qty={q}  stopPrice={lp}  id={order_id}")
        return order_id
    except (BinanceAPIException, KeyError) as e:
        print(f"  [WARN] place_limit_buy fallo: {e}")
        existing = get_open_limit_buy(limit_price)
        if existing is not None:
            order_id = order_id_of(existing)
            print(f"  [ORDER] BUY STOP recuperado tras fallo  id={order_id}")
            return order_id
        print(f"  [WARN] Sin orden abierta confirmada — no se coloco la orden")
        return None


def get_open_sl_order() -> dict | None:
    """Busca el SELL STOP activo para SYMBOL (regular o algo)."""
    try:
        for o in get_open_orders_all():
            if o["side"] == "SELL" and o["type"] in ("STOP_MARKET", "STOP"):
                return o
    except BinanceAPIException as e:
        # Devolver None hace que el caller intente colocar el SL igual
        print(f"  [WARN] get_open_sl_order: {e}")
    return None


def place_sl_order(sl_price: float, qty: float, retries: int = 2) -> str | None:
    """
    Coloca STOP_MARKET SELL para el SL. Llamar tras confirmar el fill.
    Antes de colocar, verifica si ya existe un SL abierto (evita duplicados
    si una llamada previa fallo en el parseo de la respuesta pero la orden
    si se creo del lado de Binance).
    Retorna sl_order_id, o None si DRY_RUN o si fallaron todos los intentos.
    """
    if config.DRY_RUN:
        fake_id = f"DRY-SL-{int(time.time())}"
        print(f"  [DRY] STOP_MARKET SL  stopPrice={_fmt_price(sl_price)}  -> id={fake_id}")
        return fake_id

    sp = _fmt_price(sl_price)
    q  = _fmt_qty(qty)

    # Un SELL STOP abierto solo se reutiliza si su trigger es el que queremos.
    # Si no, es un huerfano de un trade viejo: hay que CANCELARLO, no adoptarlo.
    # Los huerfanos reduceOnly acumulados bloquean el cierre de la posicion
    # (Binance rechaza con -2022 cuando ordenes reduceOnly pendientes ya cubren
    # todo el tamaño) y ademas pueden cerrar un trade futuro antes de tiempo.
    existing = get_open_sl_order()
    if existing is not None:
        existing_stop = stop_price_of(existing)
        existing_id   = order_id_of(existing)
        if abs(existing_stop - float(sp)) <= price_tick():
            print(f"  [SL] Ya existe un STOP_MARKET en {existing_stop:.2f}  id={existing_id}  "
                  f"(se reutiliza, no se duplica)")
            return existing_id
        print(f"  [SL] STOP huerfano en {existing_stop:.2f} (queremos {sp}) — cancelando")
        cancel_all_open_orders()
        time.sleep(1)
    last_err: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            # reduceOnly=true SIEMPRE. Sin el flag, un stop que se dispara
            # cuando la posicion ya no existe ABRE UN SHORT huerfano: el bot
            # lo adopta como si fuera su long, el cierre falla con -2022 y la
            # posicion corre sin control (paso el 19/8: bars_held=42/9).
            # El SL con reduceOnly dispara bien en testnet — confirmado por
            # los SL limpios a -1.00R del 4, 12 y 13 de agosto.
            resp = client().futures_create_order(
                symbol     = SYMBOL,
                side       = "SELL",
                type       = "STOP_MARKET",
                stopPrice  = sp,
                quantity   = q,
                reduceOnly = "true",
            )
            sl_order_id = order_id_of(resp)
            if not sl_order_id:
                raise KeyError(f"orderId/algoId ausente en resp: {resp}")

            print(f"  [ORDER] STOP_MARKET SL  stopPrice={sp}  id={sl_order_id}")
            return sl_order_id
        except (BinanceAPIException, KeyError) as e:
            last_err = e
            print(f"  [WARN] place_sl_order intento {attempt}/{retries} fallo: {e}")
            # -2021: stopPrice ya fue cruzado por el mercado — no reintentar,
            # el caller debe cerrar la posicion por mercado inmediatamente.
            if isinstance(e, BinanceAPIException) and e.code == -2021:
                print(f"  [WARN] SL -2021: precio ya paso el stop — cerrar por mercado")
                break
            # -4130: ya existe un SL en Binance — buscarlo y reutilizarlo.
            # No reintentar: crear otro daría el mismo error.
            if isinstance(e, BinanceAPIException) and e.code == -4130:
                existing = get_open_sl_order()
                if existing is not None:
                    sl_order_id = order_id_of(existing)
                    print(f"  [SL] SL existente recuperado via -4130  id={sl_order_id}")
                    return sl_order_id
                # Si aun no lo encontramos, buscar cualquier orden SELL abierta
                try:
                    all_orders = get_open_orders_all()
                    sell_order = next((o for o in all_orders if o["side"] == "SELL"), None)
                    if sell_order is not None:
                        sl_order_id = order_id_of(sell_order)
                        print(f"  [SL] SL encontrado (busqueda amplia)  id={sl_order_id}  "
                              f"type={sell_order.get('type')}")
                        return sl_order_id
                except BinanceAPIException:
                    pass
                print(f"  [WARN] -4130 pero no se encontro el SL existente")
                break  # no reintentar, el SL existe aunque no lo podamos leer
            # Otros errores: la orden puede haberse creado pese al error.
            existing = get_open_sl_order()
            if existing is not None:
                sl_order_id = order_id_of(existing)
                print(f"  [SL] Recuperado tras fallo de respuesta  id={sl_order_id}")
                return sl_order_id
            time.sleep(2)

    print(f"  [ERROR] No se pudo colocar ni confirmar el SL tras {retries} intentos: {last_err}")
    return None


def cancel_order(order: dict | str) -> bool:
    """Cancela una orden. Un string se interpreta como algoId (todo STOP lo es)."""
    if config.DRY_RUN:
        print(f"  [DRY] cancel_order {order}")
        return True
    algo = order["algo"] if isinstance(order, dict) else True
    oid  = order["orderId"] if isinstance(order, dict) else order
    try:
        if algo:
            client().futures_cancel_algo_order(algoId=int(oid))
        else:
            client().futures_cancel_order(symbol=SYMBOL, orderId=int(oid))
        print(f"  [ORDER] Cancel OK  id={oid}")
        return True
    except (BinanceAPIException, ValueError) as e:
        print(f"  [WARN] cancel_order {oid}: {e}")
        return False


def cancel_entry_orders() -> bool:
    """
    Cancela TODAS las BUY de entrada pendientes y verifica contra el exchange.
    True solo si se confirmo que no queda ninguna.
    """
    if config.DRY_RUN:
        print(f"  [DRY] cancel_entry_orders")
        return True
    try:
        for o in get_open_entry_orders():
            print(f"  [ORDER] Cancelando entrada pendiente  id={o['orderId']}  "
                  f"stop={o['stopPrice']:.2f}  qty={o['origQty']}")
            cancel_order(o)
        quedan = get_open_entry_orders()
    except BinanceAPIException as e:
        print(f"  [WARN] cancel_entry_orders: {e}")
        return False
    if quedan:
        print(f"  [ALERT] Quedan {len(quedan)} ordenes de entrada sin cancelar")
    return not quedan


def cancel_all_open_orders() -> None:
    """
    Cancela todas las ordenes del simbolo: regulares Y del engine algo
    (son dos endpoints distintos).
    """
    if config.DRY_RUN:
        print(f"  [DRY] cancel_all_open_orders")
        return
    for nombre, extra in (("regulares", {}), ("condicionales", {"conditional": True})):
        try:
            result = client().futures_cancel_all_open_orders(symbol=SYMBOL, **extra)
            print(f"  [ORDER] Cancel all {nombre}: {result}")
        except BinanceAPIException as e:
            print(f"  [WARN] cancel_all_open_orders ({nombre}): {e}")


def get_order_status(order_id: str) -> str:
    """
    Estado de una orden condicional (algo).
    Retorna "NEW" | "TRIGGERING" | "FILLED" | "CANCELED" | "REJECTED" |
    "EXPIRED" | "UNKNOWN".
    """
    if config.DRY_RUN:
        return "NEW"
    try:
        resp = client().futures_get_algo_order(algoId=int(order_id))
    except (BinanceAPIException, ValueError) as e:
        print(f"  [WARN] get_order_status: {e}")
        return "UNKNOWN"
    status = resp.get("algoStatus", "UNKNOWN")
    if status == "FINISHED":
        return "FILLED" if float(resp.get("actualQty") or 0) > 0 else "EXPIRED"
    if status in ("TRIGGERING", "TRIGGERED"):
        return "TRIGGERING"
    if status == "REJECTED":
        print(f"  [WARN] Orden rechazada por Binance: {resp.get('rejectReason')}")
    return status


def get_filled_entry(order_id: str) -> float | None:
    """Precio promedio de ejecucion de una orden condicional ya disparada."""
    if config.DRY_RUN or not order_id:
        return None
    try:
        resp  = client().futures_get_algo_order(algoId=int(order_id))
        price = float(resp.get("actualPrice") or 0)
        return price if price > 0 else None
    except (BinanceAPIException, ValueError):
        return None


def get_last_trade_price() -> float | None:
    """
    Precio del fill mas reciente en SYMBOL. Usado para capturar slippage en
    SL/TIME exit.

    OJO: Binance devuelve userTrades en orden ASCENDENTE — con limit=1 el
    server trunca al fill mas VIEJO de la ventana (~7 dias), no al ultimo.
    Ese bug registro salidas con precios de una semana atras ($300 abajo del
    mercado) y fundio la contabilidad. Se piden 50 y se toma el de mayor
    timestamp; si ese fill tiene mas de 10 minutos, no corresponde al cierre
    que estamos registrando y se descarta (el caller usa su fallback).
    """
    try:
        trades = client().futures_account_trades(symbol=SYMBOL, limit=50)
        if not trades:
            return None
        last   = max(trades, key=lambda t: int(t.get("time", 0)))
        age_ms = int(time.time() * 1000) - int(last.get("time", 0))
        if age_ms > 10 * 60 * 1000:
            print(f"  [WARN] Ultimo fill tiene {age_ms/60000:.0f} min de antiguedad "
                  f"— stale, se descarta")
            return None
        return float(last["price"])
    except BinanceAPIException as e:
        print(f"  [WARN] get_last_trade_price: {e}")
        return None


def close_position_market(qty: float) -> bool:
    """
    Cierra la posicion abierta con MARKET reduceOnly.

    Lee la posicion REAL para decidir lado y tamaño en vez de asumir un long
    del tamaño que dice el estado local. Si el estado quedo desincronizado
    (ej. un stop huerfano abrio un SHORT), un SELL fijo se rechaza con -2022
    y la posicion queda viva para siempre.
    """
    if config.DRY_RUN:
        print(f"  [DRY] MARKET close  qty={_fmt_qty(qty)}")
        return True

    try:
        pos = get_open_position()
    except BinanceAPIException as e:
        print(f"  [WARN] close_position_market: no se pudo leer la posicion: {e}")
        pos = None

    if pos is None:
        print(f"  [ORDER] No hay posicion abierta que cerrar")
        return True

    amt  = float(pos["positionAmt"])
    side = "SELL" if amt > 0 else "BUY"
    q    = _fmt_qty(abs(amt))

    try:
        resp = client().futures_create_order(
            symbol     = SYMBOL,
            side       = side,
            type       = "MARKET",
            quantity   = q,
            reduceOnly = "true",
        )
        print(f"  [ORDER] Market CLOSE OK  {side} qty={q}  id={order_id_of(resp)}")
        return True
    except BinanceAPIException as e:
        print(f"  [WARN] close_position_market ({side} {q}): {e}")
        # -2022/-4164: reduceOnly rechazado. Reintentar sin el flag para poder
        # salir igual (el lado ya lo tomamos de la posicion real, asi que
        # cierra de verdad y no puede abrir nada al reves).
        if e.code in (-2022, -4164):
            try:
                resp = client().futures_create_order(
                    symbol   = SYMBOL,
                    side     = side,
                    type     = "MARKET",
                    quantity = q,
                )
                print(f"  [ORDER] Market CLOSE OK (sin reduceOnly)  {side} qty={q}  "
                      f"id={order_id_of(resp)}")
                return True
            except BinanceAPIException as e2:
                print(f"  [WARN] close_position_market fallback: {e2}")
        return False
