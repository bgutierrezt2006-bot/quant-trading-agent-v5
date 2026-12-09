import os
import sys
import time
import asyncio
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo
import schedule
from logger import logger
from market_scanner import AutonomousMarketScanner
from execution import AlpacaExecutor
from realtime_stream import RealTimeTradingEngine
from notifier import DiscordNotifier

ACTIVE_WATCHLIST = ["MSFT", "AAPL", "GOOGL", "AVGO"]
NY_TZ = ZoneInfo("America/New_York")


def parse_max_runtime_minutes() -> float | None:
    """Extrae el tiempo máximo de ejecución en minutos desde CLI o variable de entorno."""
    for i, arg in enumerate(sys.argv):
        if arg == "--max-runtime-minutes" and i + 1 < len(sys.argv):
            try:
                return float(sys.argv[i + 1])
            except ValueError:
                pass
    env_val = os.getenv("MAX_RUNTIME_MINUTES")
    if env_val:
        try:
            return float(env_val)
        except ValueError:
            pass
    return None


def refresh_autonomous_watchlist() -> list[str]:
    """Ejecuta el escáner cuantitativo anual para elegir el Top 4 de activos."""
    global ACTIVE_WATCHLIST
    try:
        logger.info("🔍 Ejecutando AutonomousMarketScanner para seleccionar el Top 4 de mercados...")
        scanner = AutonomousMarketScanner()
        if hasattr(scanner, "select_top_assets"):
            selected = scanner.select_top_assets(top_n=4)
        elif hasattr(scanner, "scan_market"):
            selected = scanner.scan_market(top_n=4)
        else:
            selected = scanner.get_top_symbols(top_n=4)

        if selected:
            ACTIVE_WATCHLIST = selected
            logger.info(f"✅ ACTIVE_WATCHLIST actualizada autónomamente: {ACTIVE_WATCHLIST}")
            notifier = DiscordNotifier()
            if notifier.enabled:
                notifier.send_embed(
                    title="🎯 Watchlist Diaria Actualizada",
                    description=f"El escáner cuantitativo ha seleccionado el Top 4 de activos para hoy: **{', '.join(selected)}**.",
                    color=0x3498DB
                )
        else:
            logger.warning(f"⚠️ Escáner no devolvió activos nuevos. Manteniendo: {ACTIVE_WATCHLIST}")
    except Exception as e:
        logger.error(f"Error ejecutando AutonomousMarketScanner: {e}")
    return ACTIVE_WATCHLIST


def run_diagnostic_once():
    """Modo de prueba rápida (--test-once) para verificar caché, posiciones, escudo macro y persistencia en disco."""
    logger.info("🧪 Ejecutando diagnóstico completo V5.5 Cloud & Telemetry (--test-once)...")
    watchlist = refresh_autonomous_watchlist()
    engine = RealTimeTradingEngine(watchlist)
    engine.refresh_context_cache()

    # 1. Escudo Macro (SPY)
    macro_ok, macro_msg = engine.is_macro_regime_healthy()
    status_icon = "🟢" if macro_ok else "🔴"
    logger.info(f"🌍 [ESCUDO MACRO SPY] Estado: {status_icon} {macro_msg}")

    # 2. Filtro de Ruido de Apertura (09:30 - 09:45 AM NY)
    noise_window = engine.is_opening_noise_window()
    if noise_window:
        logger.info("⏳ [FILTRO APERTURA NY] Ventana 9:30-9:45 AM NY ACTIVA: Entradas bloqueadas por volatilidad de apertura.")
    else:
        logger.info("🕒 [FILTRO APERTURA NY] Fuera de ventana de ruido de apertura (Operativa normal permitida).")

    # 3. Evaluación de Watchlist con IA
    for sym in engine.watchlist:
        if sym not in engine.indicator_cache:
            continue
        data = engine.indicator_cache[sym]
        metrics = data["metrics"]
        news = data["news"]
        web_intel = engine.research_cache.get(sym, {})
        decision = engine.brain.evaluate_opportunity(
            symbol=sym,
            metrics=metrics,
            news=news,
            external_intel=web_intel
        )
        logger.info(
            f"📊 [DIAGNÓSTICO {sym}] Close: ${metrics['close']:.2f} | RSI: {metrics['rsi']:.2f} | "
            f"SMA50: ${metrics['sma_50']:.2f} | Acción: {decision.action} "
            f"(Conf: {decision.confidence:.2f}) -> {decision.reason}"
        )

    # 4. Auditoría de Posiciones y Profit Locks en bot_state.json
    open_positions = list(engine.open_positions_cache.keys())
    logger.info(f"💼 Posiciones abiertas detectadas en cartera: {open_positions}")

    for sym, pos in engine.open_positions_cache.items():
        if sym in engine.indicator_cache:
            metrics = engine.indicator_cache[sym]["metrics"]
            live_price = float(metrics["close"])
            entry_price = float(pos.avg_entry_price)
            atr = float(metrics.get("atr", 0.0))
            risk_1r = 2.0 * atr
            r_mult = ((live_price - entry_price) / risk_1r) if risk_1r > 0 else 0.0
            lock_status = engine.state_manager.get_profit_lock(sym)
            lock_info = f"Profit Lock Activo (${lock_status['lock_price']:.2f})" if lock_status else "Sin Profit Lock activo"
            logger.info(
                f"🔎 [AUDITORÍA POSICIÓN {sym}] Entry: ${entry_price:.2f} | Live: ${live_price:.2f} | "
                f"Retorno R: {r_mult:+.2f}R | 1R = ${risk_1r:.2f} | Estado: {lock_info}"
            )

    persisted_locks = engine.state_manager.state.get("profit_locks", {})
    logger.info(f"💾 Profit Locks registrados en bot_state.json: {persisted_locks}")

    # 5. Notificación Telemetría Discord
    engine.notifier.notify_scanner_update(watchlist, macro_msg, open_positions)
    logger.info("✅ Diagnóstico V5.5 Cloud & Telemetry completado con éxito.")


def notify_market_closed_on_start(now_ny: datetime):
    """Envía un aviso breve a Discord cuando el mercado está cerrado al iniciar y omite la sesión."""
    msg = "Mercado cerrado al iniciar — sesión omitida"
    logger.info(f"🌙 {msg} ({now_ny.strftime('%Y-%m-%d %H:%M:%S')} NY).")
    notifier = DiscordNotifier()
    if notifier.enabled:
        notifier.send_embed(
            title=f"🌙 {msg}",
            description=f"{msg} (`{now_ny.strftime('%Y-%m-%d %H:%M')} NY`).",
            color=0x95A5A6
        )


async def wait_until_ny_market_open(start_time: float, max_runtime_minutes: float | None = None):
    """Espera activamente en un bucle asíncrono (cada 15s) hasta las 09:30 AM hora de Nueva York."""
    while True:
        now_ny = datetime.now(NY_TZ)
        if now_ny.time() >= dtime(9, 30):
            logger.info(
                f"🔔 [PRE-OPEN NY] Apertura 09:30 AM NY alcanzada ({now_ny.strftime('%H:%M:%S')} NY). "
                "Iniciando operativa en vivo..."
            )
            return

        if max_runtime_minutes and ((time.time() - start_time) / 60.0) >= max_runtime_minutes:
            logger.info("⏰ [CLOUD RUNNER] Tiempo máximo alcanzado durante espera pre-apertura. Finalizando limpiamente...")
            sys.exit(0)

        logger.info(
            f"⏳ [PRE-OPEN NY] Hora actual: {now_ny.strftime('%H:%M:%S')} NY. "
            "Esperando apertura de las 09:30 AM NY (próximo chequeo en 15s)..."
        )
        await asyncio.sleep(15)


def main():
    logger.info("==================================================================")
    logger.info("🤖 AGENTE DE TRADING CUANTITATIVO AUTÓNOMO - VERSIÓN 5.5 TELEMETRY")
    logger.info("==================================================================")

    if "--test-once" in sys.argv:
        run_diagnostic_once()
        return

    max_runtime_minutes = parse_max_runtime_minutes()
    start_time = time.time()
    if max_runtime_minutes:
        logger.info(f"⏳ [CLOUD RUNNER] Límite de sesión activo: {max_runtime_minutes:.0f} minutos.")

    now_ny = datetime.now(NY_TZ)

    # Si ya cerró después de las 16:00 PM NY o es fin de semana, avisar a Discord y terminar limpiamente
    if now_ny.weekday() >= 5 or now_ny.time() >= dtime(16, 0):
        notify_market_closed_on_start(now_ny)
        return

    executor = AlpacaExecutor()

    # Si inicia en modo live entre las 09:00 y las 09:29 AM NY: ejecutar escáner matutino y esperar hasta 09:30 AM NY
    if dtime(9, 0) <= now_ny.time() < dtime(9, 30):
        logger.info(
            f"🌅 [PRE-OPEN NY] Inicio detectado entre 09:00 y 09:29 AM NY ({now_ny.strftime('%H:%M:%S')} NY). "
            "Ejecutando escáner matutino y aguardando apertura..."
        )
        refresh_autonomous_watchlist()
        asyncio.run(wait_until_ny_market_open(start_time, max_runtime_minutes))

        # Breve margen de sincronización con el reloj del servidor de Alpaca tras dar las 09:30:00 NY
        for _ in range(4):
            if executor.is_market_open():
                break
            time.sleep(5)

        if not executor.is_market_open():
            notify_market_closed_on_start(datetime.now(NY_TZ))
            return
    else:
        if not executor.is_market_open():
            notify_market_closed_on_start(now_ny)
            return
        refresh_autonomous_watchlist()

    # Programar escaneo diario antes de la apertura de NY
    schedule.every().day.at("09:00").do(refresh_autonomous_watchlist)

    while True:
        try:
            schedule.run_pending()

            # 1. Control de tiempo máximo de ejecución para Cloud Runner
            if max_runtime_minutes:
                elapsed_min = (time.time() - start_time) / 60.0
                if elapsed_min >= max_runtime_minutes:
                    logger.info(
                        f"⏰ [CLOUD RUNNER] Tiempo máximo alcanzado ({elapsed_min:.1f}m >= {max_runtime_minutes:.1f}m). "
                        "Finalizando sesión limpiamente con código 0..."
                    )
                    sys.exit(0)

            # 2. Control de cierre tras fin de jornada de Wall Street (16:00 NY)
            now_ny = datetime.now(ZoneInfo("America/New_York"))
            if not executor.is_market_open() and (now_ny.hour > 16 or (now_ny.hour == 16 and now_ny.minute >= 2)):
                if max_runtime_minutes:
                    logger.info(
                        f"🔔 [CLOUD RUNNER] Mercado de NY cerrado ({now_ny.strftime('%H:%M')} NY). "
                        "Finalizando sesión de Cloud Runner limpiamente..."
                    )
                    sys.exit(0)

            if executor.check_circuit_breaker():
                logger.warning("🚨 Circuit Breaker Diario activo. Esperando 15 minutos...")
                time.sleep(900)
                continue

            if executor.is_market_open():
                if max_runtime_minutes:
                    remaining_min = max(1.0, max_runtime_minutes - ((time.time() - start_time) / 60.0))
                    os.environ["MAX_RUNTIME_MINUTES"] = str(remaining_min)
                logger.info("🟢 Mercado ABIERTO. Conectando Motor WebSocket Continuo V5.5...")
                engine = RealTimeTradingEngine(ACTIVE_WATCHLIST)
                asyncio.run(engine.start_session())
                logger.info("⏸️ Sesión de WebSockets finalizada. Volviendo a modo vigilia...")

                if max_runtime_minutes and ((time.time() - start_time) / 60.0) >= (max_runtime_minutes - 0.5):
                    logger.info("⏰ [CLOUD RUNNER] Tiempo máximo de sesión completado. Finalizando limpiamente con código 0...")
                    sys.exit(0)

                # Si el mercado cerró durante la sesión en Cloud Runner, terminar limpiamente
                if max_runtime_minutes and not executor.is_market_open():
                    now_ny_post = datetime.now(ZoneInfo("America/New_York"))
                    if now_ny_post.hour >= 16:
                        logger.info("🔔 Mercado de NY cerrado tras la sesión. Finalizando Cloud Runner...")
                        sys.exit(0)
            else:
                logger.info("🌙 Mercado CERRADO. En vigilia activa (próximo chequeo en 60s)...")
                time.sleep(60)

        except KeyboardInterrupt:
            logger.info("🛑 Agente detenido manualmente por el usuario.")
            break
        except SystemExit:
            raise
        except Exception as e:
            logger.error(f"❌ Error en el orquestador principal: {e}")
            time.sleep(30)


if __name__ == "__main__":
    main()
