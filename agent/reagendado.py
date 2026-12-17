# agent/reagendado.py — Reagendado limpio de citas
#
# Problema que resuelve: cuando un cliente movía su cita a otro día, el bot creaba un evento
# NUEVO en Google Calendar pero dejaba el viejo. Como los recordatorios (24 h y 1 h) salen de
# Calendar, seguían avisando de la fecha anterior y pedían confirmar una cita que ya no existía.
# Aquí, al agendar una cita nueva, se borran las demás citas FUTURAS del mismo teléfono.

import logging
import re
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

logger = logging.getLogger("agentkit")

ZONA = ZoneInfo("America/Mexico_City")
_DIAS = {0: "lunes", 1: "martes", 2: "miércoles", 3: "jueves", 4: "viernes", 5: "sábado", 6: "domingo"}
DIAS_BUSQUEDA = 90
VENTANA_MISMA_CITA_H = 2   # misma ventana que el dedup existente (±2 h = es la misma cita)


def ultimos10(telefono: str) -> str:
    return re.sub(r"\D", "", telefono or "")[-10:]


def _txt(dt: datetime) -> str:
    return f"{_DIAS.get(dt.weekday(), '')} {dt.day}/{dt.month:02d} {dt.strftime('%H:%M')}"


def _a_cdmx(iso: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZONA)
        return dt.astimezone(ZONA)
    except Exception:
        return None


async def _eventos_viejos_calendar(telefono: str, nueva_fh: datetime, nuevo_evento_id: str) -> list[dict]:
    """Eventos futuros del mismo teléfono (distintos del nuevo y fuera de ±2 h del nuevo)."""
    from agent.google_calendar import obtener_eventos_rango
    t10 = ultimos10(telefono)
    if len(t10) < 10:
        return []
    ahora = datetime.now(ZONA)
    hoy = ahora.date()
    eventos = await obtener_eventos_rango(hoy, hoy + timedelta(days=DIAS_BUSQUEDA))
    viejos = []
    for ev in eventos:
        if ev.get("id") == nuevo_evento_id:
            continue
        if ultimos10(ev.get("telefono", "")) != t10:
            continue
        dt = _a_cdmx(ev.get("inicio", ""))
        if dt is None or dt <= ahora:
            continue
        if abs((dt - nueva_fh).total_seconds()) <= VENTANA_MISMA_CITA_H * 3600:
            continue   # misma cita (ajuste de minutos): no tocar
        viejos.append({**ev, "_dt": dt})
    return viejos


async def _borrar_citas_db_viejas(telefono: str, nueva_fh: datetime) -> list[datetime]:
    """Borra de `citas` las filas futuras del teléfono fuera de ±2 h de la nueva. Devuelve sus fechas."""
    from agent.memory import async_session
    from sqlalchemy import text
    t10 = ultimos10(telefono)
    if len(t10) < 10:
        return []
    nueva = nueva_fh.astimezone(ZONA).replace(tzinfo=None)
    ahora = datetime.now(ZONA).replace(tzinfo=None)
    ini, fin = nueva - timedelta(hours=VENTANA_MISMA_CITA_H), nueva + timedelta(hours=VENTANA_MISMA_CITA_H)
    async with async_session() as session:
        r = await session.execute(text(
            "SELECT id, fecha_hora FROM citas WHERE telefono LIKE :like AND fecha_hora > :ahora "
            "AND (fecha_hora < :ini OR fecha_hora > :fin)"
        ), {"like": f"%{t10}", "ahora": ahora, "ini": ini, "fin": fin})
        filas = r.fetchall()
        for fid, _ in filas:
            await session.execute(text("DELETE FROM citas WHERE id = :id"), {"id": fid})
        await session.commit()
    return [f[1] for f in filas if isinstance(f[1], datetime)]


async def reagendar_limpiando(telefono: str, nombre: str, nueva_fh: datetime, nuevo_evento_id: str) -> list[str]:
    """Quita las citas futuras anteriores del cliente. Devuelve textos de las fechas anuladas.
    Nunca lanza excepción: un fallo aquí no debe tirar la confirmación de la cita nueva."""
    anuladas: list[str] = []
    try:
        from agent.google_calendar import cancelar_cita
        for ev in await _eventos_viejos_calendar(telefono, nueva_fh, nuevo_evento_id):
            if await cancelar_cita(ev["id"]):
                from agent.confirmacion_cita import marcar_eventos
                await marcar_eventos([ev["id"]], "anulada")
                anuladas.append(_txt(ev["_dt"]))
                logger.info(f"[REAGENDADO] Evento viejo {ev['id']} ({_txt(ev['_dt'])}) borrado — tel={telefono}")
        for dt in await _borrar_citas_db_viejas(telefono, nueva_fh):
            t = _txt(dt)
            if t not in anuladas:
                anuladas.append(t)
    except Exception as e:
        logger.error(f"[REAGENDADO] Error limpiando citas previas de {telefono}: {e}")
        return anuladas

    if anuladas:
        try:
            from agent.appointment_notifications import _enviar_grupo
            await _enviar_grupo(
                f"🔄 *CITA REAGENDADA* — {nombre}\n"
                f"❌ Anulada: {', '.join(anuladas)}\n"
                f"✅ Nueva: {_txt(nueva_fh)}\n"
                f"📱 {telefono}"
            )
        except Exception as e:
            logger.warning(f"[REAGENDADO] No se pudo avisar al grupo: {e}")
    return anuladas
