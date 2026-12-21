# agent/google_calendar.py — Integración con Google Calendar

import asyncio
import base64
import json
import logging
import os
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

logger = logging.getLogger("agentkit")

ZONA = ZoneInfo("America/Mexico_City")
CALENDAR_ID = os.getenv(
    "GOOGLE_CALENDAR_ID",
    os.getenv(
        "CALENDAR_ID",
    "a80046be8b375f4a5b1c95f83bd23399a2dce7699d63e861ccc4fb594ae88e3d@group.calendar.google.com",
    ),
)
SCOPES = ["https://www.googleapis.com/auth/calendar"]
DURACION_MIN = 30
DIAS_HABILES = {0, 1, 2, 3, 4, 5, 6}  # lunes a domingo

UBICACION_MODULO = (
    "📍 *UBICACIÓN:*\n"
    "Plazuela de la Fama 1, Col. La Fama, Tlalpan\n"
    "Interior de La Comer Tlalpan (Comercial Mexicana)\n"
    "Zona de Fuentes Brotantes\n"
    "3 calles de Metrobús Ayuntamiento"
)

MSG_FUERA_HORARIO = (
    "Nuestro horario de citas es de lunes a domingo de 11:30 AM a 7:30 PM. "
    "¿En qué horario le queda mejor visitarnos? 😊"
)


def _horario_dia(weekday: int) -> tuple[time, time]:
    """Retorna (hora_inicio, hora_fin) según el día de la semana."""
    # Lunes a domingo: módulo 11:00–20:00. Citas desde 11:30; la última a las 7:30 pm
    # (media hora antes del cierre). Fin exclusivo 20:00 → último slot 19:30.
    return time(11, 30), time(20, 0)

DIAS_ES = {
    0: "lunes", 1: "martes", 2: "miércoles", 3: "jueves",
    4: "viernes", 5: "sábado", 6: "domingo",
}
MESES_ES = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril", 5: "mayo", 6: "junio",
    7: "julio", 8: "agosto", 9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}
MESES_NUM = {v: k for k, v in MESES_ES.items()}


# ─── Parseo de fechas y horas en español ─────────────────────────────────────

_DIA_A_NUM = {
    "lunes": 0, "martes": 1, "miercoles": 2, "miércoles": 2,
    "jueves": 3, "viernes": 4, "sabado": 5, "sábado": 5,
    "domingo": 6,
}

_RE_DIA = re.compile(r"\b(lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\b", re.I)
_RE_DIA_NUM = re.compile(r"\bel\s+(\d{1,2})(?:\s+de\s+(\w+))?\b", re.I)
_RE_HORA_PREP = re.compile(
    r"\ba\s+las?\s+(\d{1,2})(?::(\d{2}))?\s*(?:(am|pm|a\.m\.|p\.m\.))?\b", re.I
)
_RE_HORA_SOLA = re.compile(r"\b(\d{1,2})\s*(am|pm|a\.m\.|p\.m\.)\b", re.I)
_RE_HORA_24 = re.compile(r"\b(\d{1,2}):(\d{2})\b")

_KEYWORDS_VISITA = frozenset({
    "ir", "voy", "venir", "vengo", "paso", "pasar", "llevo", "llevar",
    "agendar", "agenda", "agendo", "cita", "reservar", "apartar",
    "disponible", "disponibilidad", "horario", "cuándo", "cuando",
    "puedo ir", "quisiera ir", "me apunto", "me anotas",
})


def detectar_intencion_agendar(texto: str) -> bool:
    """True si el mensaje contiene fecha/hora + intención de visitar el módulo."""
    t = texto.lower()
    tiene_fecha = bool(
        _RE_DIA.search(t)
        or _RE_DIA_NUM.search(t)
        or re.search(r"\bma[ñn]ana\b|\bhoy\b|\bpasado\s+ma[ñn]ana\b", t)
        or re.search(r"\bfin\s+de\s+semana\b|\besta\s+semana\b", t)
    )
    if not tiene_fecha:
        return False
    return any(kw in t for kw in _KEYWORDS_VISITA)


def parsear_fecha_en_texto(texto: str) -> date | None:
    """Extrae fecha de un mensaje en español. Retorna None si no detecta ninguna."""
    hoy = datetime.now(ZONA).date()
    t = texto.lower()

    if re.search(r"\bpasado\s+ma[ñn]ana\b", t):
        return hoy + timedelta(days=2)
    if re.search(r"\bma[ñn]ana\b", t):
        return hoy + timedelta(days=1)
    if re.search(r"\bhoy\b", t):
        return hoy

    m = _RE_DIA.search(t)
    if m:
        num = _DIA_A_NUM.get(m.group(1).lower())
        if num is not None:
            dias = (num - hoy.weekday()) % 7 or 7
            return hoy + timedelta(days=dias)

    m = _RE_DIA_NUM.search(t)
    if m:
        dia_num = int(m.group(1))
        mes_str = (m.group(2) or "").lower()
        mes = MESES_NUM.get(mes_str, hoy.month)
        try:
            candidata = date(hoy.year, mes, dia_num)
            if candidata < hoy:
                candidata = date(hoy.year + 1, mes, dia_num)
            return candidata
        except ValueError:
            pass

    return None


def parsear_fechas_en_texto(texto: str) -> list[date]:
    """Extrae una o varias fechas de un mensaje en español.

    Expresiones simples (hoy, mañana, el lunes, el sábado…) → [fecha].
    Rangos (fin de semana, esta semana) → [fecha1, fecha2, …].
    """
    hoy = datetime.now(ZONA).date()
    t = texto.lower()

    # "fin de semana" → próximo sábado + domingo
    if re.search(r"\bfin\s+de\s+semana\b", t):
        dias_hasta_sab = (5 - hoy.weekday()) % 7 or 7
        sabado = hoy + timedelta(days=dias_hasta_sab)
        return [sabado, sabado + timedelta(days=1)]

    # "esta semana" → hasta 3 días restantes de la semana en curso
    if re.search(r"\besta\s+semana\b", t):
        dias_hasta_domingo = 6 - hoy.weekday()
        if dias_hasta_domingo == 0:
            dias_hasta_domingo = 7  # hoy es domingo → mostrar semana siguiente
        fechas = [hoy + timedelta(days=i) for i in range(1, min(dias_hasta_domingo + 1, 4))]
        return fechas or [hoy + timedelta(days=1)]

    # Expresión de fecha única
    fecha = parsear_fecha_en_texto(texto)
    return [fecha] if fecha else []


def parsear_hora_en_texto(texto: str) -> time | None:
    """Extrae hora de un mensaje en español. Retorna None si no detecta ninguna."""
    t = texto.lower()

    m = _RE_HORA_PREP.search(t)
    if m:
        h, mn = int(m.group(1)), int(m.group(2) or 0)
        suf = (m.group(3) or "").lower().replace(".", "")
        if suf == "pm" and h < 12:
            h += 12
        elif suf == "am" and h == 12:
            h = 0
        try:
            return time(h, mn)
        except ValueError:
            pass

    m = _RE_HORA_SOLA.search(t)
    if m:
        h = int(m.group(1))
        suf = m.group(2).lower().replace(".", "")
        if suf == "pm" and h < 12:
            h += 12
        elif suf == "am" and h == 12:
            h = 0
        try:
            return time(h, 0)
        except ValueError:
            pass

    m = _RE_HORA_24.search(t)
    if m:
        try:
            return time(int(m.group(1)), int(m.group(2)))
        except ValueError:
            pass

    return None


# ─── Google Calendar API (sync interno, async público) ───────────────────────

def _parse_credentials(raw: str) -> dict:
    """
    Parsea GOOGLE_CREDENTIALS en 3 intentos:
    1. Base64 (Railway puede añadir saltos al string largo — se eliminan antes)
    2. JSON crudo con \\n literales (dos caracteres)
    3. JSON con saltos de línea reales en el private_key (los elimina y restaura)
    """
    raw = raw.strip()

    # Intento 1: base64 (ignorar espacios/newlines que Railway pueda insertar)
    try:
        b64_clean = raw.replace(" ", "").replace("\n", "").replace("\r", "")
        decoded = base64.b64decode(b64_clean.encode()).decode("utf-8")
        return json.loads(decoded)
    except Exception:
        pass

    # Intento 2: JSON crudo con \n como dos caracteres (backslash + n)
    try:
        return json.loads(raw.replace("\\n", "\n"))
    except Exception:
        pass

    # Intento 3: JSON con saltos de línea reales mezclados (Railway los inserta a veces)
    # Preserva los \n del private_key convirtiéndolos a placeholder antes de limpiar
    try:
        sanitized = raw.replace("\\n", "\x00NEWLINE\x00")
        sanitized = sanitized.replace("\n", "").replace("\r", "")
        sanitized = sanitized.replace("\x00NEWLINE\x00", "\\n")
        return json.loads(sanitized)
    except Exception as e:
        raise RuntimeError(f"No se pudo parsear GOOGLE_CREDENTIALS (base64, JSON literal, JSON con newlines): {e}")


def _build_service():
    raw = (
        os.getenv("GOOGLE_CREDENTIALS")
        or os.getenv("GOOGLE_CREDENTIALS_JSON")
        or os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    )
    if not raw:
        raise RuntimeError("GOOGLE_CREDENTIALS no configurado en Railway")
    info = _parse_credentials(raw)
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("calendar", "v3", credentials=creds)


def _todos_slots(fecha: date) -> list[datetime]:
    inicio, fin = _horario_dia(fecha.weekday())
    # Horario especial de un solo día (ver agent/horario.py)
    from agent.horario import horario_especial
    esp = horario_especial(fecha)
    if esp:
        inicio, fin = esp
    slots: list[datetime] = []
    dt = datetime(fecha.year, fecha.month, fecha.day, inicio.hour, inicio.minute, tzinfo=ZONA)
    fin_dt = datetime(fecha.year, fecha.month, fecha.day, fin.hour, fin.minute, tzinfo=ZONA)
    while dt < fin_dt:
        slots.append(dt)
        dt += timedelta(minutes=DURACION_MIN)
    return slots


def _slots_sync(fecha: date) -> list[str]:
    dia_nombre = DIAS_ES.get(fecha.weekday(), str(fecha.weekday()))
    logger.info(f"[CALENDAR] Fecha solicitada: {fecha} ({dia_nombre}) — weekday={fecha.weekday()}")

    if fecha.weekday() not in DIAS_HABILES:
        logger.info(f"[CALENDAR] Día no hábil, sin slots")
        return []

    from agent.horario import dia_cerrado
    if dia_cerrado(fecha):
        logger.info(f"[CALENDAR] {fecha} es día cerrado (sin laborar) — sin slots")
        return []

    todos = _todos_slots(fecha)
    todos_str = [s.strftime("%H:%M") for s in todos]
    logger.info(f"[CALENDAR] Slots generados ({len(todos)}): {', '.join(todos_str)}")

    inicio = todos[0]
    fin = todos[-1] + timedelta(minutes=DURACION_MIN)

    try:
        service = _build_service()
        items = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=inicio.isoformat(),
            timeMax=fin.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute().get("items", [])
    except RuntimeError as e:
        # Credenciales no configuradas → mostrar todos los slots sin filtrar
        logger.warning(f"[CALENDAR] Sin credenciales ({e}) — mostrando todos los slots")
        return todos_str
    except Exception as e:
        # Error de API → mostrar todos los slots para no bloquear al cliente
        logger.error(f"[CALENDAR] Error consultando API ({e}) — mostrando todos los slots")
        return todos_str

    ocupados: list[tuple[datetime, datetime]] = []
    for ev in items:
        s = ev.get("start", {}).get("dateTime")
        f = ev.get("end", {}).get("dateTime")
        if s and f:
            try:
                ocupados.append((
                    datetime.fromisoformat(s).astimezone(ZONA),
                    datetime.fromisoformat(f).astimezone(ZONA),
                ))
            except Exception:
                pass

    # Si la fecha es hoy, excluir slots que ya pasaron (+ 30 min de margen mínimo)
    hoy_cdmx = datetime.now(ZONA).date()
    ahora_limite = datetime.now(ZONA) + timedelta(minutes=30) if fecha == hoy_cdmx else None

    libres = [
        slot.strftime("%H:%M")
        for slot in todos
        if all(
            (slot + timedelta(minutes=DURACION_MIN)) <= oi or slot >= of
            for oi, of in ocupados
        )
        and (ahora_limite is None or slot >= ahora_limite)
    ]
    logger.info(
        f"[CALENDAR] Eventos ocupados: {len(ocupados)} | "
        f"Slots libres: {len(libres)} | {', '.join(libres)}"
        + (f" | filtrando pasados (límite {ahora_limite.strftime('%H:%M')})" if ahora_limite else "")
    )
    return libres


def _agendar_sync(
    nombre: str, telefono: str, dispositivo: str, problema: str, fh: datetime, asesor: str = ""
) -> dict:
    fin = fh + timedelta(minutes=DURACION_MIN)
    dia = DIAS_ES.get(fh.weekday(), "")
    mes = MESES_ES.get(fh.month, "")
    fecha_txt = f"{dia} {fh.day} de {mes}"
    hora_txt = fh.strftime("%I:%M %p").lstrip("0").replace("AM", "a.m.").replace("PM", "p.m.")

    body = {
        "summary": f"🔧 {nombre} — {dispositivo}",
        "description": (
            f"Cliente: {nombre}\n"
            f"Teléfono: {telefono}\n"
            f"Dispositivo: {dispositivo}\n"
            f"Problema: {problema}"
        ),
        "start": {"dateTime": fh.isoformat(), "timeZone": "America/Mexico_City"},
        "end": {"dateTime": fin.isoformat(), "timeZone": "America/Mexico_City"},
    }
    try:
        service = _build_service()
        creado = service.events().insert(calendarId=CALENDAR_ID, body=body).execute()
        eid = creado.get("id", "")
        logger.info(f"[CALENDAR] ✅ Cita agendada: {nombre} | {fecha_txt} {hora_txt} | id={eid}")
        linea_asesor = f"👨‍💼 Asesor: {asesor}\n" if asesor else ""
        return {
            "ok": True,
            "evento_id": eid,
            "nombre": nombre,
            "dispositivo": dispositivo,
            "fecha_texto": fecha_txt,
            "hora_texto": hora_txt,
            "confirmacion": (
                f"✅ *¡CITA CONFIRMADA!*\n\n"
                f"📋 *Resumen:*\n"
                f"👤 {nombre}\n"
                f"📱 {dispositivo}\n"
                f"⏰ {fecha_txt.capitalize()} · {hora_txt}\n"
                f"{linea_asesor}"
                f"\n{UBICACION_MODULO}\n\n"
                f"📞 Si necesitas cambiar la cita, escríbenos 😊"
            ),
        }
    except RuntimeError as e:
        logger.error(f"[CALENDAR] {e}")
        return {"ok": False, "error": str(e), "confirmacion": ""}
    except Exception as e:
        logger.error(f"[CALENDAR] Error agendando: {e}")
        return {"ok": False, "error": str(e), "confirmacion": ""}


async def obtener_slots_disponibles(fecha: date) -> list[str]:
    """Retorna HH:MM disponibles para el día. Consulta la API en un hilo separado."""
    return await asyncio.to_thread(_slots_sync, fecha)


async def agendar_cita(
    nombre: str, telefono: str, dispositivo: str, problema: str, fecha_hora: datetime, asesor: str = ""
) -> dict:
    """Crea el evento en Google Calendar. Retorna dict con ok, confirmacion, etc."""
    return await asyncio.to_thread(_agendar_sync, nombre, telefono, dispositivo, problema, fecha_hora, asesor)


def _parsear_evento(ev: dict) -> dict | None:
    """Extrae los campos relevantes de un evento de Google Calendar."""
    ev_id = ev.get("id", "")
    desc  = ev.get("description", "")
    start = ev.get("start", {}).get("dateTime", "")

    telefono = nombre = dispositivo = problema = ""
    for linea in desc.splitlines():
        if linea.startswith("Teléfono:"):
            telefono = linea.split(":", 1)[1].strip()
        elif linea.startswith("Cliente:"):
            nombre = linea.split(":", 1)[1].strip()
        elif linea.startswith("Dispositivo:"):
            dispositivo = linea.split(":", 1)[1].strip()
        elif linea.startswith("Problema:"):
            problema = linea.split(":", 1)[1].strip()

    hora_txt = fecha_txt = ""
    if start:
        try:
            dt = datetime.fromisoformat(start).astimezone(ZONA)
            hora_txt  = dt.strftime("%I:%M %p").lstrip("0").replace("AM", "a.m.").replace("PM", "p.m.")
            fecha_txt = f"{DIAS_ES.get(dt.weekday(),'')} {dt.day} de {MESES_ES.get(dt.month,'')}"
        except Exception:
            pass

    if not ev_id:
        return None

    return {
        "id":          ev_id,
        "nombre":      nombre or "cliente",
        "telefono":    telefono,
        "dispositivo": dispositivo,
        "problema":    problema,
        "hora":        hora_txt,
        "fecha_txt":   fecha_txt,
        "inicio":      start,
    }


def _eventos_proximos_sync(minutos_desde: int = 55, minutos_hasta: int = 70) -> list[dict]:
    """Retorna eventos que empiezan en la ventana [ahora+minutos_desde, ahora+minutos_hasta]."""
    ahora = datetime.now(ZONA)
    inicio_ventana = ahora + timedelta(minutes=minutos_desde)
    fin_ventana    = ahora + timedelta(minutes=minutos_hasta)

    try:
        service = _build_service()
        items = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=inicio_ventana.isoformat(),
            timeMax=fin_ventana.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute().get("items", [])
    except Exception as e:
        logger.warning(f"[CALENDAR] Error obteniendo eventos próximos: {e}")
        return []

    resultados = []
    for ev in items:
        parsed = _parsear_evento(ev)
        if parsed is None or not parsed["telefono"]:
            logger.warning(f"[CALENDAR] Evento sin teléfono ignorado: id={ev.get('id','')}")
            continue
        resultados.append(parsed)
        logger.info(f"[CALENDAR] Evento próximo: {parsed['nombre']} a las {parsed['hora']} — tel={parsed['telefono']}")

    return resultados


def _eventos_del_dia_sync(fecha_obj=None) -> list[dict]:
    """Retorna todos los eventos del día indicado (default: hoy CDMX)."""
    from datetime import date as date_t
    if fecha_obj is None:
        fecha_obj = datetime.now(ZONA).date()
    inicio = datetime(fecha_obj.year, fecha_obj.month, fecha_obj.day, 0, 0, tzinfo=ZONA)
    fin    = inicio + timedelta(days=1)
    try:
        service = _build_service()
        items = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=inicio.isoformat(),
            timeMax=fin.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute().get("items", [])
    except Exception as e:
        logger.warning(f"[CALENDAR] Error obteniendo eventos del día: {e}")
        return []
    return [p for ev in items if (p := _parsear_evento(ev))]


def _eventos_rango_sync(desde, hasta) -> list[dict]:
    """Retorna eventos entre dos fechas (date objects, CDMX)."""
    inicio = datetime(desde.year, desde.month, desde.day, 0, 0, tzinfo=ZONA)
    fin    = datetime(hasta.year, hasta.month, hasta.day, 23, 59, tzinfo=ZONA)
    try:
        service = _build_service()
        items = service.events().list(
            calendarId=CALENDAR_ID,
            timeMin=inicio.isoformat(),
            timeMax=fin.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute().get("items", [])
    except Exception as e:
        logger.warning(f"[CALENDAR] Error obteniendo eventos del rango: {e}")
        return []
    return [p for ev in items if (p := _parsear_evento(ev))]


async def obtener_eventos_proximos(minutos_desde: int = 55, minutos_hasta: int = 70) -> list[dict]:
    """Retorna eventos que empiezan en los próximos minutos indicados."""
    return await asyncio.to_thread(_eventos_proximos_sync, minutos_desde, minutos_hasta)


async def obtener_eventos_del_dia(fecha_obj=None) -> list[dict]:
    """Retorna todos los eventos del día (default: hoy CDMX)."""
    return await asyncio.to_thread(_eventos_del_dia_sync, fecha_obj)


async def obtener_eventos_rango(desde, hasta) -> list[dict]:
    """Retorna eventos entre dos fechas (date objects, CDMX)."""
    return await asyncio.to_thread(_eventos_rango_sync, desde, hasta)


async def cancelar_cita(evento_id: str) -> bool:
    def _cancel():
        try:
            _build_service().events().delete(calendarId=CALENDAR_ID, eventId=evento_id).execute()
            logger.info(f"[CALENDAR] Cancelada cita id={evento_id}")
            return True
        except Exception as e:
            logger.error(f"[CALENDAR] Error cancelando id={evento_id}: {e}")
            return False
    return await asyncio.to_thread(_cancel)


def formatear_slots_para_claude(slots: list[str], fecha: date) -> str:
    """Texto con disponibilidad real para inyectar en el contexto de Claude."""
    dia = DIAS_ES.get(fecha.weekday(), "")
    mes = MESES_ES.get(fecha.month, "")
    fecha_str = f"{dia} {fecha.day} de {mes}"

    from agent.horario import dia_cerrado, proximo_dia_abierto
    if dia_cerrado(fecha):
        sig = proximo_dia_abierto(fecha)
        return (
            f"══ {fecha_str.upper()} — MÓDULO CERRADO ══\n"
            f"⛔ Ese día NO laboramos. NO agendes cita ni emitas [[AGENDAR]]. Avisa al cliente con amabilidad "
            f"y ofrece el siguiente día de atención: {DIAS_ES[sig.weekday()]} {sig.day} de {MESES_ES[sig.month]}.\n"
            f"════════════════════════════════════════════════════"
        )

    if not slots:
        return (
            f"══ DISPONIBILIDAD REAL — {fecha_str.upper()} ══\n"
            f"⚠️ Todos los horarios de ese día están ocupados. "
            f"Sugiere los próximos 2-3 días con disponibilidad (trabajamos los 7 días de la semana).\n"
            f"════════════════════════════════════════════════════"
        )

    mañ = [s for s in slots if int(s.split(":")[0]) < 13]
    tar = [s for s in slots if 13 <= int(s.split(":")[0]) < 17]
    noc = [s for s in slots if int(s.split(":")[0]) >= 17]
    bloques = []
    if mañ:
        bloques.append(f"Mañana: {', '.join(mañ)}")
    if tar:
        bloques.append(f"Tarde: {', '.join(tar)}")
    if noc:
        bloques.append(f"Noche: {', '.join(noc)}")

    return (
        f"══ DISPONIBILIDAD REAL — {fecha_str.upper()} ══\n"
        + "\n".join(bloques)
        + "\nOfrece SOLO estos horarios. Pregunta: '¿Qué horario queda cómodo para agendar su cita? 😊' "
        + "Cuando el cliente confirme uno, incluye el tag [[AGENDAR:...]] al final de tu respuesta.\n"
        + "════════════════════════════════════════════════════"
    )


def formatear_slots_multiples_para_claude(dias: list[tuple[date, list[str]]]) -> str:
    """Disponibilidad real para uno o varios días. Inyectar en contexto de Claude."""
    if not dias:
        return (
            "══ DISPONIBILIDAD REAL ══\n"
            "⚠️ Sin horarios disponibles. Sugiere otros días (trabajamos los 7 días de la semana).\n"
            "════════════════════════════════════════════════════"
        )

    partes = []
    for fecha, slots in dias:
        dia_nombre = DIAS_ES.get(fecha.weekday(), "")
        mes_nombre = MESES_ES.get(fecha.month, "")
        fecha_str = f"{dia_nombre} {fecha.day} de {mes_nombre}"

        from agent.horario import dia_cerrado
        if dia_cerrado(fecha):
            partes.append(f"⛔ {fecha_str.capitalize()}: MÓDULO CERRADO, no laboramos ese día (NO agendar; ofrece otro día)")
            continue
        if not slots:
            partes.append(f"📅 {fecha_str.capitalize()}: Todos los horarios están ocupados ese día")
            continue

        mañ = [s for s in slots if int(s.split(":")[0]) < 13]
        tar = [s for s in slots if 13 <= int(s.split(":")[0]) < 17]
        noc = [s for s in slots if int(s.split(":")[0]) >= 17]
        bloques = []
        if mañ:
            bloques.append(f"Mañana: {', '.join(mañ)}")
        if tar:
            bloques.append(f"Tarde: {', '.join(tar)}")
        if noc:
            bloques.append(f"Noche: {', '.join(noc)}")
        partes.append(f"📅 {fecha_str.capitalize()}\n   " + " | ".join(bloques))

    return (
        "══ DISPONIBILIDAD REAL ══\n"
        + "\n".join(partes)
        + "\nOfrece SOLO estos horarios. Pregunta: '¿Qué horario queda cómodo para agendar su cita? 😊' "
        + "Cuando el cliente confirme uno, incluye el tag [[AGENDAR:...]] al final de tu respuesta.\n"
        + "════════════════════════════════════════════════════"
    )


# ─── Tag [[AGENDAR:...]] embebido en respuesta de Claude ─────────────────────

_RE_TAG = re.compile(
    r"\[\[AGENDAR:"
    r"nombre=([^|]+)\|"
    r"telefono=([^|]+)\|"
    r"dispositivo=([^|]+)\|"
    r"problema=([^|]+)\|"
    r"fecha=(\d{4}-\d{2}-\d{2})\|"
    r"hora=(\d{2}:\d{2})"
    r"\]\]",
    re.I,
)


async def obtener_citas_hoy_formateadas() -> str:
    """
    Obtiene todas las citas de hoy y retorna un reporte formateado para WhatsApp.
    """
    eventos = await obtener_eventos_del_dia()

    if not eventos:
        return "📅 *No hay citas programadas para hoy.*"

    ahora = datetime.now(ZONA)
    fecha_str = ahora.strftime("%A, %d de %B del %Y").replace("Monday", "Lunes").replace("Tuesday", "Martes").replace("Wednesday", "Miércoles").replace("Thursday", "Jueves").replace("Friday", "Viernes").replace("Saturday", "Sábado").replace("Sunday", "Domingo")

    reporte = f"📅 *CITAS DE HOY - {fecha_str.upper()}*\n\n"

    for i, evento in enumerate(eventos, 1):
        nomb
