# agent/aviso_cierre.py — Aviso a clientes con cita en días SIN LABORAR (agent/horario.py::DIAS_CERRADOS)
#
# Uso (vía endpoint /admin/avisar-cierre):
#   - Por defecto es DRY-RUN: solo lista a quién se enviaría.
#   - Con confirmar=true envía el mensaje a cada cliente con cita en un día cerrado.
# Fuentes (se unen y deduplican por teléfono+fecha): Google Calendar y tabla `citas`.

import asyncio
import logging
import random
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from agent.aviso_citas_hoy import _destino_whapi, _hora_bonita, _parsear_hora_txt, _ultimos10
from agent.horario import DIAS_CERRADOS, _txt_fecha, proximo_dia_abierto

logger = logging.getLogger("agentkit")
ZONA_CDMX = ZoneInfo("America/Mexico_City")

# Anti-duplicados en memoria: {(fecha_cita_iso, ultimos10)}
_ENVIADOS: set[tuple[str, str]] = set()


def construir_mensaje(nombre: str, fecha: date, hora_txt: str) -> str:
    nombre = (nombre or "").strip()
    saludo = f"Hola {nombre.title()} 👋" if nombre and nombre.lower() != "cliente" else "Hola 👋"
    sig = proximo_dia_abierto(fecha)
    return (
        f"{saludo} Te escribimos de Tecnology Support. Tu cita del {_txt_fecha(fecha)}"
        + (f" a las {hora_txt}" if hora_txt else "")
        + " cae en un día en que el módulo estará cerrado por descanso de fin de año 🎄."
        f"\n\nNuestro siguiente día de atención es el {_txt_fecha(sig)} a partir de las 11:30 am. "
        f"¿Qué día y horario te queda mejor para reagendar? Respóndenos por aquí 😊"
        f"\n\nOfrecemos una disculpa por las molestias 🙏"
    )


def _fechas_cerradas_futuras() -> list[date]:
    hoy = datetime.now(ZONA_CDMX).date()
    return sorted(f for f in DIAS_CERRADOS if f >= hoy)


async def _citas_calendar(fechas: list[date]) -> list[dict]:
    try:
        from agent.google_calendar import obtener_eventos_rango
        eventos = await obtener_eventos_rango(fechas[0], fechas[-1])
    except Exception as e:
        logger.warning(f"[AVISO-CIERRE] Error leyendo Google Calendar: {e}")
        return []
    out = []
    for ev in eventos:
        ini = ev.get("inicio")
        try:
            f = ini.date() if hasattr(ini, "date") else date.fromisoformat(str(ini)[:10])
        except Exception:
            continue
        if f in fechas:
            out.append({"nombre": ev.get("nombre", ""), "telefono": ev.get("telefono", ""),
                        "fecha": f, "hora": ev.get("hora", "")})
    return out


async def _citas_tabla(fechas: list[date]) -> list[dict]:
    from agent.memory import async_session
    ini = datetime(fechas[0].year, fechas[0].month, fechas[0].day)
    fin = datetime(fechas[-1].year, fechas[-1].month, fechas[-1].day) + timedelta(days=1)
    try:
        async with async_session() as session:
            r = await session.execute(
                text("SELECT nombre, telefono, fecha_hora FROM citas WHERE fecha_hora >= :ini AND fecha_hora < :fin"),
                {"ini": ini, "fin": fin},
            )
            filas = r.fetchall()
    except Exception as e:
        logger.warning(f"[AVISO-CIERRE] Error leyendo tabla citas: {e}")
        return []
    out = []
    for nombre, tel, fh in filas:
        if isinstance(fh, str):
            try:
                fh = datetime.fromisoformat(fh)
            except Exception:
                continue
        if fh and fh.date() in fechas:
            out.append({"nombre": nombre or "", "telefono": tel or "", "fecha": fh.date(),
                        "hora": _hora_bonita(fh.time())})
    return out


async def avisar_cierre(proveedor, confirmar: bool = False) -> dict:
    fechas = _fechas_cerradas_futuras()
    if not fechas:
        return {"modo": "DRY-RUN", "mensaje": "No hay días cerrados próximos."}

    todas = (await _citas_calendar(fechas)) + (await _citas_tabla(fechas))
    vistos: dict[tuple, dict] = {}
    sin_tel: list[dict] = []
    for c in todas:
        k10 = _ultimos10(c["telefono"])
        if not k10:
            sin_tel.append(c)
            continue
        vistos.setdefault((c["fecha"].isoformat(), k10), c)
    destinatarios = list(vistos.values())

    resultado = {
        "modo": "ENVIO" if confirmar else "DRY-RUN",
        "dias_cerrados": [f.isoformat() for f in fechas],
        "total_con_telefono": len(destinatarios),
        "sin_telefono (avisar a mano)": [f"{c['nombre']} {c['fecha']} {c['hora']}" for c in sin_tel],
        "enviados": [], "omitidos_ya_enviados": [], "fallidos": [],
        "ejemplo_mensaje": construir_mensaje(
            destinatarios[0]["nombre"] if destinatarios else "Juan",
            destinatarios[0]["fecha"] if destinatarios else fechas[0],
            destinatarios[0]["hora"] if destinatarios else "11:30 am",
        ),
        "destinatarios": [
            {"nombre": c["nombre"], "telefono": _destino_whapi(c["telefono"]),
             "fecha": c["fecha"].isoformat(), "hora": c["hora"]}
            for c in destinatarios
        ],
    }
    if not confirmar:
        return resultado

    from agent.memory import guardar_mensaje
    for c in destinatarios:
        clave = (c["fecha"].isoformat(), _ultimos10(c["telefono"]))
        etiqueta = f"{c['nombre']} ({c['fecha']} {c['hora']})"
        if clave in _ENVIADOS:
            resultado["omitidos_ya_enviados"].append(etiqueta)
            continue
        destino = _destino_whapi(c["telefono"])
        msg = construir_mensaje(c["nombre"], c["fecha"], c["hora"])
        try:
            ok = await proveedor.enviar_mensaje(destino, msg)
        except Exception as e:
            logger.error(f"[AVISO-CIERRE] Error enviando a {destino}: {e}")
            ok = False
        if ok:
            _ENVIADOS.add(clave)
            resultado["enviados"].append(etiqueta)
            try:
                await guardar_mensaje(destino, "assistant", msg)
            except Exception as e:
                logger.warning(f"[AVISO-CIERRE] No se guardó en historial {destino}: {e}")
        else:
            resultado["fallidos"].append(etiqueta)
        await asyncio.sleep(random.uniform(4, 9))  # pausa anti-spam
    logger.info(f"[AVISO-CIERRE] enviados={len(resultado['enviados'])} fallidos={len(resultado['fallidos'])}")
    return resultado
