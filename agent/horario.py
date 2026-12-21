# agent/horario.py — Horario de los HUMANOS (técnicos / responsables)
#
# El bot contesta 24 h (cotiza e informa), pero fuera de horario NO promete atención
# humana inmediata ("en breve", "en menos de 30 minutos"): dice cuándo se retoma.
#
# Horario del módulo (decidido por el dueño, dic 2026):
#   Lunes a domingo 11:00–20:00
# Los humanos retoman la atención a partir del horario de citas: 11:30 todos los días.
# "Fuera de horario" = desde que cierra el módulo (20:00) hasta las 11:30 del día siguiente.

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ZONA_CDMX = ZoneInfo("America/Mexico_City")

APERTURA_HUMANOS = {d: time(11, 30) for d in range(7)}
CIERRE_MODULO = {d: time(20, 0) for d in range(7)}
# Horario ESPECIAL de un solo día (fuerza mayor). Se aplica SOLO en la fecha indicada y
# se apaga solo al día siguiente; no hay que revertir nada.
#   fecha -> (apertura, cierre)
HORARIO_ESPECIAL = {
    date(2026, 11, 22): (time(14, 0), time(19, 0)),  # domingo: 2:00 pm a 7:00 pm
}
# Días SIN LABORAR (módulo cerrado). El bot NO agenda citas esos días y avisa al cliente.
# Se apaga solo: pasada la fecha ya no aplica. fecha -> motivo
DIAS_CERRADOS = {
    date(2026, 12, 24): "Nochebuena",
    date(2026, 12, 25): "Navidad",
    date(2026, 12, 31): "Fin de Año",
    date(2027, 1, 1): "Año Nuevo",
}
_MESES = ["", "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def dia_cerrado(fecha: date) -> bool:
    """True si el módulo NO labora ese día (no se agenda)."""
    return fecha in DIAS_CERRADOS


def _txt_fecha(f: date) -> str:
    return f"{_DIAS[f.weekday()]} {f.day} de {_MESES[f.month]}"


def proximo_dia_abierto(fecha: date) -> date:
    """Primer día laborable posterior a `fecha`."""
    d = fecha + timedelta(days=1)
    while dia_cerrado(d):
        d += timedelta(days=1)
    return d


def mensaje_dia_cerrado(fecha: date) -> str:
    """Mensaje fijo al cliente cuando pide cita en un día cerrado."""
    sig = proximo_dia_abierto(fecha)
    return (
        f"Ese día ({_txt_fecha(fecha)}) el módulo estará cerrado por descanso de fin de año 🎄. "
        f"Con gusto te agendo otro día; nuestro siguiente día de atención es el {_txt_fecha(sig)} "
        f"a partir de las 11:30 am. ¿Qué día y horario te queda mejor? 😊"
    )


def _cierres_vigentes(hoy: date, dias: int = 14) -> list[date]:
    """Días cerrados desde hoy hasta hoy+dias (para avisar proactivamente)."""
    return sorted(f for f in DIAS_CERRADOS if hoy <= f <= hoy + timedelta(days=dias))


def _ahora(ahora: datetime | None = None) -> datetime:
    return (ahora or datetime.now(ZONA_CDMX)).astimezone(ZONA_CDMX)


def horario_especial(fecha: date) -> tuple[time, time] | None:
    """(apertura, cierre) si esa fecha tiene horario especial; si no, None."""
    return HORARIO_ESPECIAL.get(fecha)


def _apertura(fecha: date) -> time:
    esp = horario_especial(fecha)
    return esp[0] if esp else APERTURA_HUMANOS[fecha.weekday()]


def _cierre(fecha: date) -> time:
    esp = horario_especial(fecha)
    return esp[1] if esp else CIERRE_MODULO[fecha.weekday()]


def _hora_txt(t: time) -> str:
    h12 = t.hour % 12 or 12
    return f"{h12}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}"


def fuera_de_horario(ahora: datetime | None = None) -> bool:
    a = _ahora(ahora)
    if dia_cerrado(a.date()):
        return True  # día sin laborar: todo el día fuera de horario
    return a.time() < _apertura(a.date()) or a.time() >= _cierre(a.date())


def proxima_apertura(ahora: datetime | None = None) -> datetime:
    a = _ahora(ahora)
    if not dia_cerrado(a.date()):
        ap_hoy = _apertura(a.date())
        hoy = a.replace(hour=ap_hoy.hour, minute=ap_hoy.minute, second=0, microsecond=0)
        if a < hoy:
            return hoy
    m = a + timedelta(days=1)
    while dia_cerrado(m.date()):  # saltar días sin laborar
        m += timedelta(days=1)
    t = _apertura(m.date())
    return m.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)


def minutos_hasta_apertura(ahora: datetime | None = None) -> int:
    return max(1, int((proxima_apertura(ahora) - _ahora(ahora)).total_seconds() // 60))


def texto_retoma(ahora: datetime | None = None) -> str:
    """'hoy a partir de las 11:30', 'mañana a partir de las 11:30'."""
    a = _ahora(ahora)
    ap = proxima_apertura(a)
    hora = ap.strftime("%H:%M").lstrip("0") if ap.hour < 12 else _hora_txt(ap.time())
    if ap.date() == a.date():
        cuando = "hoy"
    elif ap.date() == (a + timedelta(days=1)).date():
        cuando = "mañana"
    else:
        cuando = f"el {_DIAS[ap.weekday()]}"
    return f"{cuando} a partir de las {hora}"


# Promesas de atención inmediata → se reemplazan fuera de horario
_FUERA = "Nuestro equipo está fuera de horario"


def ajustar_promesas(texto: str, ahora: datetime | None = None) -> str:
    """Fuera de horario, cambia 'en breve' / 'en 30 minutos' por cuándo se retoma la atención."""
    if not texto or not fuera_de_horario(ahora) or _FUERA in texto:
        return texto
    r = texto_retoma(ahora)
    reglas = [
        (r"En un lapso no mayor a 30 minutos un técnico especialista te atenderá personalmente",
         f"{_FUERA}: un técnico especialista te atenderá {r}"),
        (r"en menos de 30 minutos", r),
        (r"En breve le escribe por este mismo chat\.?",
         f"{_FUERA}; le escribe {r} por este mismo chat."),
        (r"y en breve le confirmamos\.?", f"y le confirmamos {r} ({_FUERA.lower()})."),
        (r"Le regresamos el mensaje con la información en breve\.?",
         f"{_FUERA}; le regresamos el mensaje con la información {r}."),
        # Cotizaciones que da el técnico (ej. ampliación de memoria): de madrugada no hay "instantes"
        (r"[Ee]n (unos )?instantes le cotizamos", f"le enviamos la cotización {r}"),
        (r"[Ee]n (unos )?(instantes|minutos) le (enviamos|mandamos|damos|confirmamos)",
         rf"le \3 {r}"),
    ]
    out = texto
    for patron, nuevo in reglas:
        # Respetar mayúscula si la frase original iniciaba oración ("En instantes…" → "Le enviamos…")
        out = re.sub(patron, lambda m, n=nuevo: (lambda x: x[:1].upper() + x[1:] if m.group(0)[:1].isupper() else x)(
            m.expand(n)), out)
    return out


def nota_claude(ahora: datetime | None = None) -> str:
    """Contexto para la IA cuando el equipo humano está fuera de horario ('' si está en horario)."""
    a = _ahora(ahora)
    esp = horario_especial(a.date())
    aviso_esp = ""
    if esp:
        aviso_esp = (
            f"⚠️ HORARIO ESPECIAL DE HOY (fuerza mayor): hoy el módulo atiende SOLO de {_hora_txt(esp[0])} "
            f"a {_hora_txt(esp[1])}. Si el cliente pregunta el horario, o si vas a dar el horario de HOY, "
            f"usa ESTE y no el horario normal. Citas de hoy: solo dentro de ese horario; si pide una hora "
            f"antes de las {_hora_txt(esp[0])}, ofrécele pasar a partir de las {_hora_txt(esp[0])} o reagendar "
            f"para otro día. Pide una disculpa breve por la molestia si cambia su plan. "
            f"Para otros días el horario normal no cambia.\n"
        )
    cierres = _cierres_vigentes(a.date())
    aviso_cierre = ""
    if cierres:
        lista = ", ".join(_txt_fecha(f) for f in cierres)
        aviso_cierre = (
            f"⛔ DÍAS SIN LABORAR (módulo CERRADO, no hay citas ni atención): {lista}. "
            f"NUNCA agendes ni ofrezcas cita en esas fechas ni emitas [[AGENDAR]] para ellas. "
            f"Si el cliente pide uno de esos días, avísale con amabilidad que ese día no laboramos y "
            f"ofrécele el siguiente día de atención. Si menciona que vendrá en esas fechas, aclárale que "
            f"estaremos cerrados. Si hoy es previo a un cierre, menciónalo brevemente una sola vez "
            f"al hablar de citas o visitas (no lo repitas en cada mensaje).\n"
        )
    if dia_cerrado(a.date()):
        aviso_cierre += (
            f"⚠️ HOY el módulo está CERRADO ({DIAS_CERRADOS[a.date()]}): no hay atención presencial ni citas hoy. "
            f"Puedes cotizar e informar; di que retomamos {texto_retoma(ahora)}.\n"
        )
    aviso_esp = aviso_cierre + aviso_esp
    if not fuera_de_horario(ahora):
        return aviso_esp.rstrip("\n")
    return aviso_esp + (
        f"⚠️ NOTA SISTEMA — FUERA DE HORARIO: el equipo humano está fuera de horario y retoma la atención "
        f"{texto_retoma(ahora)}. Puedes cotizar, dar información y agendar citas dentro del horario de citas. "
        f"NO prometas que un técnico o responsable responderá 'en breve', 'en unos minutos' o 'ahorita': "
        f"di que retomamos {texto_retoma(ahora)}."
    )
