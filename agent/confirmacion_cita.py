# agent/confirmacion_cita.py — Confirmación SÍ / CANCELAR de citas (24 h antes)
#
# Flujo:
#   1. ~24 h antes el recordatorio pide responder SÍ o CANCELAR y deja la cita "pendiente".
#   2. SÍ       → cita "confirmada"; aviso SOLO a Christian.
#      CANCELAR → se borra el evento de Calendar (libera el horario); aviso SOLO a Christian.
#   3. Sin respuesta: ~3 h antes un segundo aviso; ~1.5 h antes la cita se LIBERA
#      (se borra de Calendar) y se avisa al cliente y a Christian.
# Solo se interpretan palabras exactas y solo si el cliente tiene una cita pendiente.

import logging
import os
import re
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

logger = logging.getLogger("agentkit")

ZONA = ZoneInfo("America/Mexico_City")
CHRISTIAN_NUMERO = os.getenv("CHRISTIAN_NUMERO", "5541576331")
HORAS_AVISO2 = float(os.getenv("CONFIRMACION_AVISO2_HORAS", "3"))
HORAS_LIBERAR = float(os.getenv("CONFIRMACION_LIBERAR_HORAS", "1.5"))
MIN_ENTRE_AVISO2_Y_LIBERAR = 60

PALABRAS_SI = {"si", "sii", "siii", "confirmo", "confirmado", "confirmada", "si confirmo",
               "si confirmo asistencia", "confirmo asistencia", "ahi estare", "si voy", "claro que si"}
PALABRAS_CANCELAR = {"cancelar", "cancelo", "cancela", "cancelar cita", "cancelo cita",
                     "cancelar la cita", "no puedo", "no puedo ir", "no voy a poder", "no voy a ir"}

_tabla_lista = False


def _normalizar(t: str) -> str:
    t = unicodedata.normalize("NFD", (t or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def interpretar(texto: str) -> str | None:
    """'si' | 'cancelar' | None. Solo coincidencia exacta (tras normalizar), para no confundir
    frases largas ('si pero cambiar a domingo') con una confirmación."""
    n = _normalizar(texto)
    if n in PALABRAS_SI:
        return "si"
    if n in PALABRAS_CANCELAR:
        return "cancelar"
    return None


def _t10(tel: str) -> str:
    return re.sub(r"\D", "", tel or "")[-10:]


async def _asegurar_tabla():
    global _tabla_lista
    if _tabla_lista:
        return
    from agent.memory import async_session
    async with async_session() as s:
        await s.execute(text("""
            CREATE TABLE IF NOT EXISTS confirmaciones_cita (
                evento_id TEXT PRIMARY KEY,
                telefono TEXT NOT NULL,
                nombre TEXT DEFAULT '',
                fecha_hora TIMESTAMP NOT NULL,
                estado TEXT NOT NULL DEFAULT 'pendiente',
                aviso2_en TIMESTAMP,
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """))
        await s.commit()
    _tabla_lista = True


def _a_dt(v) -> datetime | None:
    """SQLite devuelve texto en consultas crudas; PostgreSQL devuelve datetime."""
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).replace("Z", ""))


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(ZONA).replace(tzinfo=None)


def _ahora() -> datetime:
    return datetime.now(ZONA).replace(tzinfo=None)


async def registrar_pendiente(evento_id: str, telefono: str, nombre: str, inicio_iso: str) -> None:
    try:
        dt = datetime.fromisoformat(inicio_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZONA)
        await _asegurar_tabla()
        from agent.memory import async_session
        async with async_session() as s:
            ya = await s.execute(text("SELECT 1 FROM confirmaciones_cita WHERE evento_id=:e"), {"e": evento_id})
            if ya.first() is None:
                await s.execute(text(
                    "INSERT INTO confirmaciones_cita (evento_id, telefono, nombre, fecha_hora, estado) "
                    "VALUES (:e, :t, :n, :f, 'pendiente')"),
                    {"e": evento_id, "t": telefono, "n": nombre, "f": _naive(dt)})
                await s.commit()
    except Exception as e:
        logger.error(f"[CONFIRMACION] No se pudo registrar pendiente {evento_id}: {e}")


async def estado_evento(evento_id: str) -> str | None:
    try:
        await _asegurar_tabla()
        from agent.memory import async_session
        async with async_session() as s:
            r = await s.execute(text("SELECT estado FROM confirmaciones_cita WHERE evento_id=:e"), {"e": evento_id})
            fila = r.first()
            return fila[0] if fila else None
    except Exception:
        return None


async def marcar_eventos(evento_ids: list[str], estado: str) -> None:
    """Usado por el reagendado: las citas anuladas dejan de estar pendientes."""
    if not evento_ids:
        return
    try:
        await _asegurar_tabla()
        from agent.memory import async_session
        async with async_session() as s:
            for e in evento_ids:
                await s.execute(text("UPDATE confirmaciones_cita SET estado=:s WHERE evento_id=:e AND estado='pendiente'"),
                                {"s": estado, "e": e})
            await s.commit()
    except Exception as e:
        logger.warning(f"[CONFIRMACION] No se pudo marcar {evento_ids}: {e}")


async def _pendiente_de(telefono: str) -> dict | None:
    t10 = _t10(telefono)
    if len(t10) < 10:
        return None
    await _asegurar_tabla()
    from agent.memory import async_session
    async with async_session() as s:
        r = await s.execute(text(
            "SELECT evento_id, telefono, nombre, fecha_hora FROM confirmaciones_cita "
            "WHERE telefono LIKE :l AND estado='pendiente' AND fecha_hora > :ahora "
            "ORDER BY fecha_hora ASC LIMIT 1"), {"l": f"%{t10}", "ahora": _ahora()})
        f = r.first()
    if not f:
        return None
    return {"evento_id": f[0], "telefono": f[1], "nombre": f[2], "fecha_hora": _a_dt(f[3])}


def _fmt(dt: datetime) -> str:
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    h = dt.strftime("%I:%M %p").lstrip("0").replace("AM", "a.m.").replace("PM", "p.m.")
    return f"{dias[dt.weekday()]} {dt.day}/{dt.month:02d} a las {h}"


async def _avisar_christian(proveedor, mensaje: str) -> None:
    try:
        from agent.commands import _formatear_numero_destino
        num, _ = _formatear_numero_destino(CHRISTIAN_NUMERO)
        await proveedor.enviar_mensaje(num or CHRISTIAN_NUMERO, mensaje)
    except Exception as e:
        logger.error(f"[CONFIRMACION] No se pudo avisar a Christian: {e}")


async def procesar_respuesta(telefono: str, texto: str, proveedor) -> str | None:
    """Si el mensaje es SÍ/CANCELAR y hay cita pendiente, la procesa y devuelve la respuesta
    para el cliente. Si no aplica, devuelve None (el mensaje sigue su flujo normal)."""
    decision = interpretar(texto)
    if not decision:
        return None
    try:
        cita = await _pendiente_de(telefono)
    except Exception as e:
        logger.error(f"[CONFIRMACION] Error consultando pendiente de {telefono}: {e}")
        return None
    if not cita:
        return None

    from agent.memory import async_session
    nombre, fh = cita["nombre"] or "cliente", cita["fecha_hora"]
    if decision == "si":
        async with async_session() as s:
            await s.execute(text("UPDATE confirmaciones_cita SET estado='confirmada' WHERE evento_id=:e"),
                            {"e": cita["evento_id"]})
            await s.commit()
        await _avisar_christian(proveedor, f"✅ {nombre} CONFIRMÓ su cita del {_fmt(fh)}\n📱 {telefono}")
        logger.info(f"[CONFIRMACION] {telefono} confirmó {cita['evento_id']}")
        return f"¡Perfecto, {nombre}! 😊 Quedó confirmada tu cita del {_fmt(fh)}. Te esperamos."

    from agent.google_calendar import cancelar_cita
    ok = await cancelar_cita(cita["evento_id"])
    async with async_session() as s:
        await s.execute(text("UPDATE confirmaciones_cita SET estado='cancelada' WHERE evento_id=:e"),
                        {"e": cita["evento_id"]})
        await s.execute(text("DELETE FROM citas WHERE telefono LIKE :l AND fecha_hora = :f"),
                        {"l": f"%{_t10(telefono)}", "f": fh})
        await s.commit()
    await _avisar_christian(
        proveedor,
        f"❌ {nombre} CANCELÓ su cita del {_fmt(fh)} — horario liberado"
        f"{'' if ok else ' (⚠️ no se pudo borrar de Calendar, revísalo)'}\n📱 {telefono}")
    logger.info(f"[CONFIRMACION] {telefono} canceló {cita['evento_id']} (calendar_ok={ok})")
    return (f"Listo, {nombre}, cancelamos tu cita del {_fmt(fh)} y liberamos el horario. "
            f"Si quieres reprogramarla, dime qué día y hora te acomoda 😊")


async def _evento_sigue_en_calendar(evento_id: str, fh: datetime) -> bool:
    from agent.google_calendar import obtener_eventos_rango
    d = fh.date()
    eventos = await obtener_eventos_rango(d, d)
    return any(e.get("id") == evento_id for e in eventos)


async def revisar_pendientes(proveedor) -> None:
    """Corre en el loop de recordatorios (cada 10 min): segundo aviso y liberación."""
    from agent.memory import async_session, guardar_mensaje
    from agent.google_calendar import cancelar_cita
    from agent.commands import _formatear_numero_destino
    await _asegurar_tabla()
    ahora = _ahora()
    async with async_session() as s:
        r = await s.execute(text(
            "SELECT evento_id, telefono, nombre, fecha_hora, aviso2_en FROM confirmaciones_cita "
            "WHERE estado='pendiente'"))
        filas = r.fetchall()

    for evento_id, tel, nombre, fh, aviso2 in filas:
        fh, aviso2 = _a_dt(fh), _a_dt(aviso2)
        nombre = nombre or "cliente"
        faltan_h = (fh - ahora).total_seconds() / 3600
        if faltan_h <= 0:
            async with async_session() as s:
                await s.execute(text("UPDATE confirmaciones_cita SET estado='vencida' WHERE evento_id=:e"), {"e": evento_id})
                await s.commit()
            continue
        if faltan_h > HORAS_AVISO2:
            continue
        if not await _evento_sigue_en_calendar(evento_id, fh):
            # Alguien lo movió/borró a mano: no avisar nada al cliente.
            await marcar_eventos([evento_id], "anulada")
            continue
        num, adv = _formatear_numero_destino(tel)
        if adv or not num:
            continue

        if aviso2 is None:
            msg = (f"Hola {nombre} 😊 aún no tenemos tu confirmación para tu cita de {_fmt(fh)}.\n"
                   f"Responde *SÍ* para confirmar o *CANCELAR* si no puedes venir. "
                   f"Si no recibimos respuesta, liberaremos ese horario.")
            if await proveedor.enviar_mensaje(num, msg):
                await guardar_mensaje(num, "assistant", msg)
            async with async_session() as s:
                await s.execute(text("UPDATE confirmaciones_cita SET aviso2_en=:a WHERE evento_id=:e"),
                                {"a": ahora, "e": evento_id})
                await s.commit()
            continue

        if faltan_h <= HORAS_LIBERAR and (ahora - aviso2).total_seconds() >= MIN_ENTRE_AVISO2_Y_LIBERAR * 60:
            ok = await cancelar_cita(evento_id)
            async with async_session() as s:
                await s.execute(text("UPDATE confirmaciones_cita SET estado='liberada' WHERE evento_id=:e"), {"e": evento_id})
                await s.execute(text("DELETE FROM citas WHERE telefono LIKE :l AND fecha_hora = :f"),
                                {"l": f"%{_t10(tel)}", "f": fh})
                await s.commit()
            msg = (f"Hola {nombre}, como no recibimos tu confirmación liberamos tu cita de {_fmt(fh)}. "
                   f"Si aún quieres venir, escríbenos y con gusto te apartamos otro horario 😊")
            if await proveedor.enviar_mensaje(num, msg):
                await guardar_mensaje(num, "assistant", msg)
            await _avisar_christian(
                proveedor,
                f"⏳ Sin respuesta de {nombre}: cita del {_fmt(fh)} LIBERADA"
                f"{'' if ok else ' (⚠️ no se pudo borrar de Calendar, revísalo)'}\n📱 {tel}")
            logger.info(f"[CONFIRMACION] Cita {evento_id} liberada por falta de respuesta (calendar_ok={ok})")
