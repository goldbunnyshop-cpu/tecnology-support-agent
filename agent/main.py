# agent/main.py — Servidor FastAPI + Webhook de WhatsApp
# Generado por AgentKit

import os
import asyncio
import logging
import pytz
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo

from typing import Optional, List

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse, JSONResponse
from pydantic import BaseModel
from sqlalchemy import select, text
from dotenv import load_dotenv

from agent.brain import generar_respuesta
from agent.horario import fuera_de_horario, minutos_hasta_apertura, nota_claude
from agent.cliente_foraneo import cliente_foraneo_en_historial, NOTA_FORANEO
from agent.filtro_domicilio import evaluar_domicilio, mensaje_grupo_domicilio
from agent.memory import (
    inicializar_db, guardar_mensaje, obtener_historial,
    obtener_perfil, guardar_nombre_cliente,
    actualizar_visita_cliente, agregar_dispositivo_cliente,
    pausar_conversacion, esta_pausada,
    mensaje_ya_procesado, marcar_mensaje_procesado,
    confirmacion_cita_ya_enviada, marcar_confirmacion_cita_enviada,
    guardar_categoria_dispositivo,
    Mensaje, async_session,
)
from agent.profile import (
    extraer_nombre_de_mensaje,
    extraer_nombre_de_historial_asistente,
    detectar_dispositivo_en_texto,
    construir_contexto_cliente,
    log_estado_memoria,
)
from agent.providers import obtener_proveedor
from agent.leads import (
    crear_o_actualizar_lead,
    obtener_o_asignar_asesor,
    obtener_resumen_leads,
    obtener_todos_los_leads_detalle,
    programar_retoma,
    cancelar_retoma,
    marcar_presupuesto_enviado,
)
from agent.followup import iniciar_scheduler
from agent.reports import generar_reporte_excel
from agent.import_chats import importar_todos_los_chats
from agent.cita_detector import guardar_cita_automatica, existe_cita_cercana
from agent.commands import procesar_comando_grupo
from agent.commands_control import (
    procesar_comando_control,
    validar_numero_activo,
    detener_numero,
    numero_esta_stopped,
)
from agent.notifications import (
    detectar_y_notificar_christian,
    notificar_christian_vision,
    notificar_cita_agendada,
    GRUPO_INTERNO,
)
from agent.google_calendar import (
    detectar_intencion_agendar,
    parsear_fechas_en_texto,
    obtener_slots_disponibles,
    formatear_slots_multiples_para_claude,
    agendar_cita,
    obtener_citas_hoy_formateadas,
    UBICACION_MODULO,
    DIAS_ES,
    MESES_ES,
)

import httpx
from agent.providers.base import unir_mensaje
from agent.vision import (
    descargar_media,
    descargar_media_por_id,
    analizar_imagen_bytes,
    analizar_thumbnail_b64,
    construir_respuesta_cliente,
    respuesta_foto_equipo,
    PEDIR_FOTO_TRASERA,
    FOTO_TRASERA_RECIBIDA,
    mensaje_grupo_foto_trasera,
    numero_mencion,
    construir_contexto_historial,
)

load_dotenv()

ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
log_level = logging.DEBUG if ENVIRONMENT == "development" else logging.INFO
logging.basicConfig(level=log_level)
logger = logging.getLogger("agentkit")

# Reducir ruido de librerias en produccion
if ENVIRONMENT != "development":
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

# Silenciar warning del cache de discovery de Google API
logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)

ZONA_CDMX = ZoneInfo("America/Mexico_City")
proveedor = obtener_proveedor()
PORT = int(os.getenv("PORT", 8000))

# ── Menú inicial de categoría de dispositivo ────────────────────────────────────
# Se envía solo a clientes SIN historial (primera interacción).
# El cliente responde 1-4 y el agente guarda la categoría en su perfil.
_MENU_INICIAL = (
    "👋 Bienvenido/a a *Tecnology Support*\n"
    "Soy tu asistente virtual. Estoy aquí para ayudarte con cotizaciones, citas y dudas 😊\n\n"
    "¿Con qué tipo de dispositivo necesitas ayuda?\n\n"
    "1️⃣  Celular / Smartphone\n"
    "2️⃣  Consola de videojuegos\n"
    "3️⃣  Laptop / PC\n"
    "4️⃣  Tableta\n\n"
    "Responde con el número de tu opción 👆"
)

# Mapeo de selección → categoría interna
_MENU_OPCIONES: dict[str, str] = {
    "1": "celular", "celular": "celular", "celulares": "celular", "smartphone": "celular",
    "2": "consola", "consola": "consola", "consolas": "consola", "videojuegos": "consola",
    "ps4": "consola", "ps5": "consola", "xbox": "consola", "nintendo": "consola", "switch": "consola",
    "3": "laptop", "laptop": "laptop", "laptops": "laptop", "pc": "laptop", "computadora": "laptop",
    "4": "tableta", "tableta": "tableta", "tablet": "tableta", "tabletas": "tableta", "ipad": "tableta",
}

# Confirmación al seleccionar categoría
_MENU_CONFIRMACION: dict[str, str] = {
    "celular":  "¡Perfecto! Cuéntame, ¿qué modelo de celular tienes y qué le está pasando? 📱",
    "consola":  "¡Perfecto! ¿Qué consola es y cuál es el problema o servicio que necesitas? 🎮",
    "laptop":   "¡Perfecto! ¿Cuál es la marca/modelo de tu laptop y qué le está pasando? 💻",
    "tableta":  "¡Perfecto! ¿Cuál es el modelo de tu tableta y qué servicio necesitas? 📲",
}

# Números internos — la pausa NO debe activarse si el destinatario es uno de estos
_NUMERO_NEGOCIO   = os.getenv("NUMERO_NEGOCIO",   "5659866275")
_NUMERO_CHRISTIAN = os.getenv("NUMERO_CHRISTIAN",  "5541576331")
_NUMEROS_INTERNOS = {_NUMERO_NEGOCIO, _NUMERO_CHRISTIAN}
_NUMERO_EXCEPCION_PRUEBAS = os.getenv("NUMERO_EXCEPCION_PRUEBAS", "5627557362")

# PAUSA_ACTIVA = False: el bot se pausaba a sí mismo al enviar respuestas.
# La pausa manual se activa con el comando "pausa: NÚMERO" desde el grupo.
PAUSA_ACTIVA = False

# Locks por número de teléfono — evita procesar dos mensajes del mismo cliente en paralelo
_locks: dict[str, asyncio.Lock] = {}

# Referencias a tareas de procesamiento en segundo plano (evita que el GC las elimine)
_tareas_fondo: set[asyncio.Task] = set()


def _obtener_lock(telefono: str) -> asyncio.Lock:
    if telefono not in _locks:
        _locks[telefono] = asyncio.Lock()
    return _locks[telefono]


def _es_numero_interno(telefono: str) -> bool:
    """True si el teléfono pertenece a la empresa/equipo, no a un cliente."""
    return any(telefono.endswith(n) or n.endswith(telefono) for n in _NUMEROS_INTERNOS)


def _es_numero_excepcion_pruebas(telefono: str) -> bool:
    """True si el telefono esta marcado para pruebas y debe saltar sleep/pausas."""
    n = (telefono or "").strip()
    e = (_NUMERO_EXCEPCION_PRUEBAS or "").strip()
    return bool(e) and (n.endswith(e) or e.endswith(n))

_DIAS_ES = {0: "lunes", 1: "martes", 2: "miércoles", 3: "jueves", 4: "viernes", 5: "sábado", 6: "domingo"}
_MESES_ES = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril", 5: "mayo", 6: "junio",
    7: "julio", 8: "agosto", 9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}


def _ctx_fecha_cdmx() -> str:
    """Bloque de contexto con fecha y hora actual de CDMX para inyectar en cada respuesta."""
    hoy = datetime.now(ZONA_CDMX)
    man = hoy + timedelta(days=1)
    pas = hoy + timedelta(days=2)
    return (
        f"══ FECHA Y HORA ACTUAL — CDMX ══\n"
        f"Hoy: {_DIAS_ES[hoy.weekday()]} {hoy.day} de {_MESES_ES[hoy.month]} {hoy.year} · {hoy.strftime('%H:%M')}\n"
        f"Mañana: {_DIAS_ES[man.weekday()]} {man.day} de {_MESES_ES[man.month]}\n"
        f"Pasado mañana: {_DIAS_ES[pas.weekday()]} {pas.day} de {_MESES_ES[pas.month]}\n"
        f"NUNCA le preguntes al cliente qué día o fecha es — ya la tienes.\n"
        f"════════════════════════════════════════════════════"
    )

RESPUESTA_IMAGEN_FALLBACK = (
    "Recibí tu imagen \U0001f4f8 En cuanto un especialista la revise te contactamos. "
    "Mientras tanto, ¿puedes describirme qué le pasa a tu equipo?"
)
RESPUESTA_VIDEO_FALLBACK = (
    "Recibí tu video \U0001f3a5 Lo revisaremos con atención. "
    "¿Puedes contarme brevemente qué falla presenta tu equipo mientras lo analizamos?"
)


def parsear_tag_agendar(texto: str) -> Optional[dict]:
    """
    Extrae el tag [[AGENDAR:...]] de la respuesta de Claude.

    Formato esperado:
    [[AGENDAR:nombre=Mario|telefono=521...|dispositivo=PS4|problema=Mantenimiento|fecha=2026-05-15|hora=18:00]]
    """
    patron = r"\[\[AGENDAR:([^\]]+)\]\]"
    match = re.search(patron, texto)
    if not match:
        return None
    contenido = match.group(1)
    datos = {}
    for campo in contenido.split("|"):
        if "=" in campo:
            clave, valor = campo.split("=", 1)
            datos[clave.strip()] = valor.strip()
    # Validar campos mínimos
    if not all(k in datos for k in ["nombre", "dispositivo", "problema", "fecha", "hora"]):
        return None
    return datos


async def _avisar_estatus(telefono: str, texto: str) -> None:
    """Aviso al grupo: el cliente pregunta si su equipo ya está listo. Máx. uno cada 2 horas."""
    from agent.estatus_equipo import mensaje_grupo_estatus
    from agent.memory import cita_notificada_ya_enviada, registrar_cita_notificada
    from agent.appointment_notifications import _enviar_grupo
    ahora = datetime.now(ZONA_CDMX)
    clave = f"estatus:{telefono}:{ahora:%Y-%m-%d}:{ahora.hour // 2}"
    if await cita_notificada_ya_enviada(clave, "estatus"):
        return
    await registrar_cita_notificada(clave, "estatus", telefono, False, False)
    ok = await _enviar_grupo(mensaje_grupo_estatus(telefono, texto))
    logger.info(f"[ESTATUS] Aviso al grupo — {telefono} — {'✅' if ok else '❌'}")


async def _avisar_upgrade(telefono: str, texto: str, historial: list[dict], asesor: str) -> None:
    """Avisa al grupo interno de una venta de mejora. Máximo un aviso por cliente al día."""
    from agent.venta_upgrade import mensaje_grupo_upgrade
    from agent.memory import cita_notificada_ya_enviada, registrar_cita_notificada
    from agent.appointment_notifications import _enviar_grupo
    clave = f"upgrade:{telefono}:{datetime.now(ZONA_CDMX):%Y-%m-%d}"
    if await cita_notificada_ya_enviada(clave, "upgrade"):
        return
    await registrar_cita_notificada(clave, "upgrade", telefono, False, False)
    ok = await _enviar_grupo(mensaje_grupo_upgrade(telefono, texto, historial, asesor))
    logger.info(f"[UPGRADE] Aviso de venta de mejora al grupo — {telefono} — {'✅' if ok else '❌'}")


class _DiaCerrado(Exception):
    """El [[AGENDAR]] cae en un día sin laborar: no se agenda."""


class _CitaYaExiste(Exception):
    """El [[AGENDAR]] corresponde a una cita que ya está guardada."""


def quitar_tags(texto: str) -> str:
    """Remueve los tags [[AGENDAR:...]] de la respuesta antes de enviar al cliente."""
    return re.sub(r"\[\[AGENDAR:[^\]]+\]\]", "", texto).strip()


def cargar_blacklist() -> set[str]:
    try:
        with open("config/blacklist.txt", "r", encoding="utf-8") as f:
            return {l.strip() for l in f if l.strip() and not l.startswith("#")}
    except FileNotFoundError:
        return set()


BLACKLIST: set[str] = cargar_blacklist()


def es_horario_nocturno() -> bool:
    return 0 <= datetime.now(ZONA_CDMX).hour < 6


def calcular_hora_retoma_utc() -> datetime:
    ahora_cdmx = datetime.now(ZONA_CDMX)
    retoma_cdmx = ahora_cdmx + timedelta(hours=7)
    min_reapertura = ahora_cdmx.replace(hour=6, minute=30, second=0, microsecond=0)
    if retoma_cdmx < min_reapertura:
        retoma_cdmx = min_reapertura
    return retoma_cdmx.astimezone(timezone.utc).replace(tzinfo=None)


async def manejar_mensaje_nocturno(telefono: str, contenido: str, asesor: str) -> None:
    respuesta = (
        f"Hola, soy {asesor} de Tecnology Support. Gracias por escribirnos. "
        f"En este momento estamos fuera de horario y retomamos atencion a partir de las 6:00 AM. "
        f"Deje tu mensaje registrado con prioridad y te escribire en cuanto iniciemos."
    )
    await guardar_mensaje(telefono, "user", contenido)
    await guardar_mensaje(telefono, "assistant", _para_historial(respuesta))
    await proveedor.enviar_mensaje(telefono, respuesta)
    retoma_utc = calcular_hora_retoma_utc()
    await programar_retoma(telefono, retoma_utc, datetime.utcnow())
    logger.info(f"Retoma programada para {telefono} a las {retoma_utc} UTC")


async def _actualizar_perfil_cliente(telefono: str, texto: str, asesor: str):
    """Actualiza visita y detecta dispositivo en background tras cada mensaje."""
    await actualizar_visita_cliente(telefono, asesor)
    dispositivo = detectar_dispositivo_en_texto(texto)
    if dispositivo:
        await agregar_dispositivo_cliente(telefono, dispositivo)


async def _analizar_y_responder_imagen(msg, historial: list, asesor: str) -> str:
    """Descarga la imagen (URL o media_id), la analiza con Vision y responde al cliente."""
    whapi_token = os.getenv("WHAPI_TOKEN", "")
    resultado = None

    logger.info(
        f"[IMG] telefono={msg.telefono} media_url='{(msg.media_url or '')[:60]}' "
        f"media_id='{getattr(msg, 'media_id', '')}' mime='{getattr(msg, 'media_mime_type', '')}'"
    )

    # WAHA: la media se descarga del propio servidor WAHA (X-Api-Key), no de Whapi
    if hasattr(proveedor, "descargar_media") and msg.media_url:
        resultado = await proveedor.descargar_media(msg.media_url)
        if resultado is None:
            return RESPUESTA_IMAGEN_FALLBACK

    # Intento 1: URL directa del payload
    if resultado is None and msg.media_url and whapi_token:
        resultado = await descargar_media(msg.media_url, whapi_token)

    # Intento 2: fallback por media_id si URL falla o está vacía
    if resultado is None:
        media_id = getattr(msg, "media_id", "")
        mime = getattr(msg, "media_mime_type", "image/jpeg") or "image/jpeg"
        if media_id and whapi_token:
            resultado = await descargar_media_por_id(media_id, whapi_token, mime)
        else:
            logger.warning(f"[IMG] Sin media_url ni media_id para {msg.telefono}")

    if resultado is None:
        return RESPUESTA_IMAGEN_FALLBACK

    imagen_bytes, mime_type = resultado
    analisis = await analizar_imagen_bytes(imagen_bytes, mime_type)

    if not analisis:
        return RESPUESTA_IMAGEN_FALLBACK

    # (C) Guardar contexto útil en historial para que el siguiente mensaje tenga info
    contexto_hist = construir_contexto_historial(analisis, "imagen")
    await guardar_mensaje(msg.telefono, "user", contexto_hist)

    # ── Respuesta consciente del historial ───────────────────────────────────────
    # Si el cliente ya tiene contexto previo (modelo y problema ya establecidos),
    # usar generar_respuesta para que Claude responda de forma coherente y no
    # re-pregunte lo que ya se sabe. construir_respuesta_cliente es solo para
    # clientes nuevos sin ningún historial previo.
    _fija_foto = respuesta_foto_equipo(analisis, historial)
    if _fija_foto:
        respuesta = _fija_foto
    elif historial and len(historial) >= 2:
        _desc_analisis = (
            f"[ANÁLISIS VISUAL DE IMAGEN RECIBIDA]\n"
            f"Dispositivo (estimación de la IA, NO confirmada): {analisis.get('tipo_dispositivo', '')} "
            f"{analisis.get('marca', '')} {analisis.get('modelo_probable', '')}\n"
            f"Daño visible: {analisis.get('dano_visible', 'no determinado')}\n"
            f"Nota técnica: {analisis.get('nota_tecnica', '')}\n\n"
            f"REGLAS CRÍTICAS:\n"
            f"- NO describas al cliente lo que se ve en la foto (ni daño, ni estado de la pantalla, "
            f"ni el modelo que parece). Solo agradece la foto y avanza en la atención.\n"
            f"- El modelo que dijo el CLIENTE es el que vale. La marca/modelo de este análisis es una "
            f"estimación de la IA y NO se usa si el cliente ya dijo su modelo (ni en citas ni en cotizaciones).\n"
            f"- No preguntes de nuevo el modelo ni el problema si ya están en la conversación."
        )
        _ctx_vision = f"{_ctx_fecha_cdmx()}\n\n{_desc_analisis}"
        respuesta = await generar_respuesta(
            "[El cliente envió una foto de su dispositivo]",
            historial,
            asesor=asesor,
            contexto_cliente=_ctx_vision,
        )
    else:
        # Cliente nuevo sin contexto previo → respuesta genérica de visión
        respuesta = construir_respuesta_cliente(analisis, "image", asesor)

    # (A) Reenviar imagen original + análisis a Christian
    asyncio.create_task(
        notificar_christian_vision(
            proveedor, msg.telefono, historial, analisis, "image",
            imagen_bytes=imagen_bytes, imagen_mime=mime_type,
        )
    )

    # (B) Llegó la foto trasera → avisar al grupo mencionando a Christian y pausar 2 h
    #     (solo se pausa si el aviso llegó, para no dejar al cliente sin respuesta)
    if respuesta == FOTO_TRASERA_RECIBIDA:
        try:
            from agent.appointment_notifications import _enviar_grupo
            from agent.notifications import CHRISTIAN_NUMERO
            _ok = await _enviar_grupo(
                mensaje_grupo_foto_trasera(msg.telefono, analisis, historial, CHRISTIAN_NUMERO),
                mentions=[numero_mencion(CHRISTIAN_NUMERO)],
            )
            if _ok:
                if fuera_de_horario():
                    await pausar_conversacion(msg.telefono, minutos=minutos_hasta_apertura())
                else:
                    await pausar_conversacion(msg.telefono, horas=2)
                logger.info(f"[IMG] Foto trasera de {msg.telefono} → aviso al grupo + pausa")
            else:
                logger.error(f"[IMG] Aviso de foto trasera falló — {msg.telefono} NO se pausó")
        except Exception as e:
            logger.error(f"[IMG] Error en aviso/pausa de foto trasera: {e}")
    return respuesta


async def _analizar_y_responder_video(msg, historial: list, asesor: str) -> str:
    """Analiza el thumbnail del video con Vision y retorna la respuesta al cliente."""
    analisis = {}

    if msg.media_thumbnail_b64:
        analisis = await analizar_thumbnail_b64(msg.media_thumbnail_b64)
    else:
        logger.info(f"Sin thumbnail para video de {msg.telefono} — usando fallback")

    if not analisis:
        return RESPUESTA_VIDEO_FALLBACK

    # Igual que con fotos: no describir el video; pedir la foto trasera para identificar el modelo
    respuesta = respuesta_foto_equipo(analisis, historial)
    if respuesta == PEDIR_FOTO_TRASERA:
        respuesta = PEDIR_FOTO_TRASERA.replace("la foto", "el video").replace("📸", "🎥")
    asyncio.create_task(
        notificar_christian_vision(proveedor, msg.telefono, historial, analisis, "video")
    )
    return respuesta


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Importar y crear tablas
    from agent.leads import Lead, _migrar_columnas  # noqa: F401

    # 1. Verificar Railway + SQLite
    from agent.memory import DATABASE_URL as _db_url
    if "sqlite" in _db_url and os.getenv("RAILWAY_SERVICE_ID"):
        logger.warning(
            "[INIT] ⚠️ RAILWAY DETECTADO pero DATABASE_URL apunta a SQLite local.\n"
            "       Los datos NO persistirán al reiniciar el contenedor.\n"
            "       Configura DATABASE_URL con PostgreSQL de Railway."
        )

    # 2. Inicializar BD general (conversaciones, perfiles)
    await inicializar_db()
    logger.info("[INIT] Base de datos de conversaciones lista")

    # 2b. Inicializar SQLite del catálogo de precios y precargarlo
    try:
        from agent.pricing_sheets import _init_catalog_db, _cargar_catalogo_sheets
        await _init_catalog_db()
        catalogo = await _cargar_catalogo_sheets()
        total = sum(len(v) for v in catalogo.values())
        logger.info(f"[INIT] Catálogo de precios listo — {total} productos")
    except Exception as e:
        logger.warning(f"[INIT] Catálogo de precios no disponible al arrancar: {e}")

    # 2. Crear tabla `leads` si no existe + agregar columnas
    try:
        await _migrar_columnas()
        logger.info("[INIT] Tabla 'leads' creada/actualizada en PostgreSQL")
    except Exception as e:
        logger.warning(f"[INIT] Error en migración de leads: {e}")

    # 3. Inicializar CRM (Google Sheets) — DESACTIVADO TEMPORALMENTE
    # TODO: Configurar credenciales de Google Sheets antes de activar
    # from agent.crm import inicializar_crm
    # await inicializar_crm()
    # logger.info("[INIT] CRM (Google Sheets) listo")

    # 4. Mensaje de inicio
    logger.info(f"[INIT] Servidor listo — Puerto: {PORT} | Proveedor: {proveedor.__class__.__name__}")

    # 5. Iniciar scheduler principal — orquesta TODO en segundo plano:
    #    seguimientos, retomas, recordatorios de cita, notificaciones a Ulises,
    #    resumen diario de citas (9 AM), alertas de presupuesto/factura y reporte semanal.
    #    (la causa del crash era el puerto en el Dockerfile, no los schedulers)
    scheduler_task = asyncio.create_task(iniciar_scheduler())
    logger.info("[INIT] ✅ Scheduler principal activo")

    # 5b. Reconciliación de la etiqueta 📌 (detiene chats marcados aunque se haya perdido el webhook)
    from agent import etiqueta_stop as _etq_stop
    pin_task = asyncio.create_task(_etq_stop.loop_reconciliar(_es_numero_interno))
    logger.info("[INIT] ✅ Reconciliación de etiqueta 📌 activa")

    yield

    # Cleanup
    if scheduler_task:
        scheduler_task.cancel()
    pin_task.cancel()
    logger.info("[SHUTDOWN] Servidor detenido")


app = FastAPI(
    title="Tecnology Support — WhatsApp AI Agent",
    version="2.1.0",
    lifespan=lifespan,
)

# ── Helper: comprimir cotizaciones antes de guardar en historial ───────────────
_RE_PRECIO_HIST = re.compile(r'\$[\d,]+')


def _para_historial(respuesta: str) -> str:
    """
    Guarda una versión compacta de las cotizaciones en el historial de conversación.
    El cliente recibe el texto completo; en memoria se guarda solo el resumen.
    Esto evita que el historial crezca con bloques de precios completos y reduce
    el consumo de tokens en cada turno siguiente de Claude.

    Ejemplo:
      Entrada:  "📱 *iPhone 15 Plus*\n✅ Calidad Genérica: $2,800 MXN\n✅ Original: $3,500 MXN\n..."
      Salida:   "[Cotización enviada: iPhone 15 Plus — $2,800–$3,500 MXN]"
    """
    respuesta = unir_mensaje(respuesta)
    if len(respuesta) <= 200:
        return respuesta  # Respuesta corta → guardar completa
    if not _RE_PRECIO_HIST.search(respuesta):
        return respuesta  # Sin precios → no es cotización, guardar completa

    # Extraer primera línea significativa (suele ser el nombre del dispositivo)
    lineas = [l.strip().replace("*", "").replace("_", "") for l in respuesta.split("\n") if l.strip()]
    precios_str = _RE_PRECIO_HIST.findall(respuesta)
    if not precios_str or not lineas:
        return respuesta[:200] + "…"

    # Calcular rango de precios
    try:
        nums = [float(p.replace("$", "").replace(",", "")) for p in precios_str]
        p_min = f"${min(nums):,.0f}"
        p_max = f"${max(nums):,.0f}"
        rango = f"{p_min}–{p_max}" if p_min != p_max else p_min
    except (ValueError, TypeError):
        rango = precios_str[0]

    primer_linea = lineas[0][:60]  # máx 60 chars del título
    return f"[Cotización enviada: {primer_linea} — {rango} MXN]"


@app.get("/")
async def health_check():
    return {"status": "ok", "service": "Tecnology Support AgentKit v2.1"}


class ResetChatRequest(BaseModel):
    telefono: str


@app.post("/admin/reset-chat")
async def admin_reset_chat(payload: ResetChatRequest, request: Request):
    """Resetea historial operativo de un telefono (requiere X-Admin-Token)."""
    admin_token = os.getenv("ADMIN_TOKEN", "").strip()
    token_header = request.headers.get("X-Admin-Token", "").strip()
    if not admin_token or token_header != admin_token:
        raise HTTPException(status_code=401, detail="No autorizado")

    telefono = (payload.telefono or "").strip()
    if not telefono:
        raise HTTPException(status_code=400, detail="telefono requerido")

    like_a = f"%{telefono}%"
    resumen: dict[str, int] = {}
    async with async_session() as session:
        deletes = {
            "mensajes": "DELETE FROM mensajes WHERE telefono LIKE :like",
            "clientes_perfil": "DELETE FROM clientes_perfil WHERE telefono LIKE :like",
            "leads": "DELETE FROM leads WHERE telefono LIKE :like",
            "pausas": "DELETE FROM pausas WHERE cliente_telefono LIKE :like",
            "mensajes_procesados": "DELETE FROM mensajes_procesados WHERE telefono LIKE :like",
            "citas_notificadas": "DELETE FROM citas_notificadas WHERE cliente_tel LIKE :like",
            "confirmaciones_citas_enviadas": "DELETE FROM confirmaciones_citas_enviadas WHERE cliente_telefono LIKE :like",
            "citas_recordatorio": "DELETE FROM citas_recordatorio WHERE telefono LIKE :like",
            "citas": "DELETE FROM citas WHERE telefono LIKE :like",
        }
        for tabla, sql in deletes.items():
            try:
                r = await session.execute(text(sql), {"like": like_a})
                resumen[tabla] = int(r.rowcount or 0)
            except Exception:
                resumen[tabla] = -1
        await session.commit()

    logger.info(f"[ADMIN] Reset chat aplicado para {telefono}: {resumen}")
    return {"ok": True, "telefono": telefono, "resumen": resumen}


@app.post("/admin/reload-catalogo")
async def admin_reload_catalogo(request: Request):
    """
    Fuerza recarga del catálogo de precios desde Google Sheets.
    Útil cuando actualizas precios en Sheets y no quieres esperar 24h.
    Requiere header: X-Admin-Token
    """
    admin_token = os.getenv("ADMIN_TOKEN", "").strip()
    token_header = request.headers.get("X-Admin-Token", "").strip()
    if not admin_token or token_header != admin_token:
        raise HTTPException(status_code=401, detail="No autorizado")

    try:
        from agent.pricing_sheets import recargar_catalogo_forzado
        catalogo = await recargar_catalogo_forzado()
        total = sum(len(v) for v in catalogo.values())
        logger.info(f"[ADMIN] Catálogo recargado manualmente — {total} productos")
        return {"ok": True, "productos": total, "hojas": list(catalogo.keys())}
    except Exception as e:
        logger.error(f"[ADMIN] Error recargando catálogo: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/avisar-citas-hoy")
@app.post("/admin/avisar-citas-hoy")
async def admin_avisar_citas_hoy(request: Request, confirmar: bool = False):
    """
    Avisa a todos los clientes con cita HOY que se atiende de 2pm a 7pm (fuerza mayor).
    Sin ?confirmar=true es DRY-RUN (solo lista destinatarios y el mensaje).
    Requiere header X-Admin-Token, o ?token=... (para abrirlo desde el navegador del celular).
    """
    admin_token = os.getenv("ADMIN_TOKEN", "").strip()
    token_header = (request.headers.get("X-Admin-Token", "") or request.query_params.get("token", "")).strip()
    if not admin_token or token_header != admin_token:
        raise HTTPException(status_code=401, detail="No autorizado")

    from agent.aviso_citas_hoy import avisar_citas_hoy
    try:
        if confirmar:
            # Envío en segundo plano (pausas de 4-9 s entre mensajes exceden el timeout HTTP)
            simulado = await avisar_citas_hoy(proveedor, confirmar=False)
            asyncio.create_task(avisar_citas_hoy(proveedor, confirmar=True))
            simulado["modo"] = "ENVIO INICIADO EN SEGUNDO PLANO (revisa logs: [AVISO-HOY])"
            return simulado
        return await avisar_citas_hoy(proveedor, confirmar=False)
    except Exception as e:
        logger.error(f"[ADMIN] Error en avisar-citas-hoy: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/avisar-cierre")
@app.post("/admin/avisar-cierre")
async def admin_avisar_cierre(request: Request, confirmar: bool = False):
    """
    Avisa a los clientes con cita en días SIN LABORAR (agent/horario.py::DIAS_CERRADOS).
    Sin ?confirmar=true es DRY-RUN (solo lista destinatarios y el mensaje).
    Requiere header X-Admin-Token, o ?token=... (para abrirlo desde el navegador).
    """
    admin_token = os.getenv("ADMIN_TOKEN", "").strip()
    token_header = (request.headers.get("X-Admin-Token", "") or request.query_params.get("token", "")).strip()
    if not admin_token or token_header != admin_token:
        raise HTTPException(status_code=401, detail="No autorizado")

    from agent.aviso_cierre import avisar_cierre
    try:
        if confirmar:
            simulado = await avisar_cierre(proveedor, confirmar=False)
            asyncio.create_task(avisar_cierre(proveedor, confirmar=True))
            simulado["modo"] = "ENVIO INICIADO EN SEGUNDO PLANO (revisa logs: [AVISO-CIERRE])"
            return simulado
        return await avisar_cierre(proveedor, confirmar=False)
    except Exception as e:
        logger.error(f"[ADMIN] Error en avisar-cierre: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/diagnostico/grupos")
async def diagnostico_grupos():
    """
    Lista los grupos de WhatsApp que Whapi puede ver para este bot.
    Sirve para encontrar el chat_id de "Taller Interno TS" y ponerlo en GRUPO_CHRISTIAN_INTERNO.
    """
    import httpx as _httpx
    token = os.getenv("WHAPI_TOKEN", "")
    if not token:
        return {"error": "WHAPI_TOKEN no configurado"}
    try:
        async with _httpx.AsyncClient(timeout=15) as http:
            r = await http.get(
                "https://gate.whapi.cloud/chats",
                headers={"Authorization": f"Bearer {token}"},
                params={"count": 100},
            )
            if r.status_code != 200:
                return {"error": f"Whapi HTTP {r.status_code}", "respuesta": r.text[:300]}
            grupos = []
            for chat in r.json().get("chats", []):
                chat_id = chat.get("id", "")
                if chat_id.endswith("@g.us"):
                    grupos.append({
                        "id": chat_id,
                        "nombre": chat.get("name", "") or chat.get("subject", "") or "(sin nombre)",
                    })
            return {
                "total_grupos_visibles": len(grupos),
                "grupos": grupos,
                "config_actual": {
                    "GRUPO_CHRISTIAN_INTERNO": os.getenv("GRUPO_CHRISTIAN_INTERNO", "").strip() or "(no configurado)",
                    "GRUPO_INTERNO_NOMBRE": os.getenv("GRUPO_INTERNO_NOMBRE", "Taller Interno TS"),
                },
                "siguiente_paso": (
                    "Copia el 'id' del grupo correcto y ponlo como GRUPO_CHRISTIAN_INTERNO "
                    "en Railway → Variables."
                ),
            }
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


@app.post("/diagnostico/probar-grupo")
async def diagnostico_probar_grupo():
    """Envía mensaje de prueba al grupo configurado para verificar la conexión."""
    from agent.appointment_notifications import _enviar_grupo
    mensaje_test = (
        "🧪 *PRUEBA DE NOTIFICACIÓN*\n"
        f"Si recibes este mensaje, el grupo está bien configurado.\n"
        f"Timestamp: {datetime.now(ZONA_CDMX).isoformat()}"
    )
    try:
        ok = await _enviar_grupo(mensaje_test)
        return {"enviado": ok, "mensaje": "Revisa el grupo de WhatsApp. Si no llegó, revisa logs de Railway."}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


@app.get("/leads")
async def ver_leads(detalle: bool = False, estados: str = "todos"):
    """
    GET /leads              — resumen de conteos por estado y fuente
    GET /leads?detalle=true — lista completa con nombre, dispositivo, estado y último mensaje
    """
    import json as _json
    if not detalle:
        return await obtener_resumen_leads()

    leads = await obtener_todos_los_leads_detalle()
    if estados != "todos":
        filtrar = [e.strip() for e in estados.split(",")]
        leads = [l for l in leads if l.estado in filtrar]
    resultado = []
    for lead in leads:
        perfil = await obtener_perfil(lead.telefono)
        historial = await obtener_historial(lead.telefono, limite=4)
        nombre = (perfil.nombre or "") if perfil else ""
        dispositivos: list[str] = []
        if perfil:
            try:
                dispositivos = _json.loads(perfil.dispositivos_json or "[]")
            except Exception:
                dispositivos = []
        ultimo_contenido = ""
        if historial:
            ultimo_contenido = historial[-1]["content"][:200]
        resultado.append({
            "telefono":              lead.telefono,
            "nombre":                nombre,
            "asesor":                lead.asesor_asignado or "",
            "estado":                lead.estado,
            "prioridad":             lead.prioridad,
            "dispositivos":          dispositivos[-3:] if dispositivos else [],
            "fuente":                lead.fuente,
            "seguimientos_enviados": lead.seguimientos_enviados,
            "seguimiento_realizado": lead.seguimiento_realizado,
            "ultimo_mensaje":        lead.ultimo_mensaje.isoformat() if lead.ultimo_mensaje else None,
            "ultimo_contenido":      ultimo_contenido,
            "conversacion_reciente": [
                {"rol": m["role"], "texto": m["content"][:150]}
                for m in historial
            ],
            "creado":                lead.created_at.isoformat() if lead.created_at else None,
        })
    return {"total": len(resultado), "leads": resultado}


@app.post("/reporte")
async def generar_reporte_manual():
    ruta = await generar_reporte_excel()
    return {"status": "ok", "archivo": ruta}


@app.post("/importar-chats")
async def importar_chats_endpoint(
    desde: str | None = None,
    mensajes: int = 200,
    reimportar: bool = False,
):
    """
    Importa y clasifica chats de Whapi.

    Params:
        desde      — Fecha de corte ISO (YYYY-MM-DD). Solo procesa mensajes >= esa fecha.
        mensajes   — Mensajes a traer por chat (default 200, max recomendado 500).
        reimportar — Si True, fuerza reimportación de chats ya en DB.

    Ejemplo: POST /importar-chats?desde=2026-03-19&mensajes=200&reimportar=true
    """
    from datetime import date as date_type
    fecha_desde: date_type | None = None
    if desde:
        try:
            fecha_desde = date_type.fromisoformat(desde)
        except ValueError:
            return {"status": "error", "detalle": f"Fecha inválida: '{desde}'. Usa formato YYYY-MM-DD."}

    asyncio.create_task(_importar_y_reportar(fecha_desde, mensajes, reimportar))
    return {
        "status": "ok",
        "mensaje": "Importación iniciada en segundo plano.",
        "parametros": {
            "desde":      str(fecha_desde) if fecha_desde else "sin filtro",
            "mensajes":   mensajes,
            "reimportar": reimportar,
        },
    }


async def _importar_y_reportar(
    desde=None,
    mensajes_por_chat: int = 200,
    reimportar: bool = False,
):
    resumen = await importar_todos_los_chats(
        desde=desde,
        mensajes_por_chat=mensajes_por_chat,
        reimportar=reimportar,
    )
    if resumen["clientes_nuevos_encontrados"] > 0:
        await generar_reporte_excel()
    logger.info(f"[IMPORT] Resumen final: {resumen}")


@app.get("/webhook")
@app.get("/webhook/messages")
@app.get("/webhook/messages/messages")
async def webhook_verificacion(request: Request):
    resultado = await proveedor.validar_webhook(request)
    if resultado is not None:
        return PlainTextResponse(str(resultado))
    return {"status": "ok"}


# ── Messenger ────────────────────────────────────────────────────────────────

@app.get("/messenger")
async def messenger_verificacion(request: Request):
    """Meta verifica el webhook con un GET antes de activarlo."""
    from agent.providers.messenger import ProveedorMessenger
    messenger = ProveedorMessenger()
    resultado = await messenger.validar_webhook(request)
    if resultado is not None:
        return PlainTextResponse(str(resultado))
    return {"status": "ok"}


@app.post("/messenger")
async def messenger_handler(request: Request):
    """Recibe mensajes de Messenger y los procesa igual que WhatsApp."""
    from agent.providers.messenger import ProveedorMessenger
    messenger = ProveedorMessenger()
    try:
        mensajes = await messenger.parsear_webhook(request)
        for msg in mensajes:
            if not msg.texto:
                continue
            historial = await obtener_historial(msg.telefono, limite=20)
            asesor = await obtener_o_asignar_asesor(msg.telefono)
            await crear_o_actualizar_lead(msg.telefono, fuente="messenger", asesor_asignado=asesor)
            await actualizar_visita_cliente(msg.telefono, asesor)

            perfil = await obtener_perfil(msg.telefono)
            contexto_cliente = construir_contexto_cliente(perfil, asesor) if perfil else ""

            partes_ctx = [_ctx_fecha_cdmx()]
            if contexto_cliente:
                partes_ctx.append(contexto_cliente)
            partes_ctx.append(f"Canal: Facebook Messenger")
            contexto_extra = "\n\n".join(partes_ctx)

            # Servicio a domicilio: si se transfiere, avisar al grupo (Messenger no tiene pausa)
            _dec_dom = evaluar_domicilio(msg.texto, historial)
            if _dec_dom and _dec_dom.transferir:
                try:
                    from agent.appointment_notifications import _enviar_grupo
                    _aviso = mensaje_grupo_domicilio(msg.telefono, _dec_dom, historial, msg.texto)
                    _aviso = _aviso.split("\n\n⏸️")[0] + "\n\n💬 Canal: *Facebook Messenger* — contestar desde la página."
                    await _enviar_grupo(_aviso)
                except Exception as e:
                    logger.error(f"[DOMICILIO] Error avisando al grupo (Messenger): {e}")

            respuesta = await generar_respuesta(msg.texto, historial, asesor, contexto_extra)
            await guardar_mensaje(msg.telefono, "user", msg.texto)
            await guardar_mensaje(msg.telefono, "assistant", _para_historial(respuesta))
            await messenger.enviar_mensaje(msg.telefono, respuesta)

            logger.info(f"[MESSENGER] {msg.telefono} → {respuesta[:60]}")
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"[MESSENGER] Error: {e}")
        return {"status": "ok"}


@app.post("/webhook")
@app.post("/webhook/messages")
@app.post("/webhook/messages/messages")
@app.api_route("/webhook/chats", methods=["POST", "PATCH"])
@app.api_route("/webhook/chats/patch", methods=["POST", "PATCH"])
@app.api_route("/webhook/chats/chats", methods=["POST", "PATCH"])
async def webhook_handler(request: Request):
    # ⚠️ Responder 200 a Whapi de INMEDIATO y procesar en segundo plano.
    # Si se procesa inline, la llamada a Claude (5-15s) agota el timeout del webhook
    # de Whapi → marca el webhook como fallido y reintenta (duplicados + lentitud).
    # ── Etiqueta 📌 (evento chats.patch de Whapi): detiene/reactiva el bot en ese chat ──
    try:
        _body_evento = await request.json()  # Starlette lo cachea; el provider lo vuelve a leer
        if isinstance(_body_evento, dict) and "chats_updates" in _body_evento:
            from agent import etiqueta_stop

            async def _avisar_pin(texto: str):
                await proveedor.enviar_mensaje(GRUPO_INTERNO, texto)

            tarea = asyncio.create_task(
                etiqueta_stop.procesar_chats_patch(_body_evento, _es_numero_interno, _avisar_pin)
            )
            _tareas_fondo.add(tarea)
            tarea.add_done_callback(_tareas_fondo.discard)
            return {"status": "ok"}
    except Exception as e:
        logger.error(f"[WEBHOOK] Error revisando evento de etiquetas: {e}")

    try:
        # No leer request.body() aquí — el provider lo lee con request.json()
        mensajes = await proveedor.parsear_webhook(request)
    except Exception as e:
        logger.error(f"[WEBHOOK] Error parseando webhook: {e}")
        return {"status": "ok"}

    if mensajes:
        tarea = asyncio.create_task(_procesar_lote_mensajes(mensajes))
        _tareas_fondo.add(tarea)
        tarea.add_done_callback(_tareas_fondo.discard)
    return {"status": "ok"}


_RE_SALUDO = re.compile(
    r"^(?:hola+|ola|holi|buen(?:as|os)?(?: (?:dias|tardes|noches))?|hey|que tal|saludos|"
    r"info|informacion|mas informacion|quiero (?:mas )?informacion|me interesa|"
    r"(?:hola )?(?:quiero|quisiera|me gustaria) (?:cotizar|una cotizacion|informes|informacion)|"
    r"(?:hola )?(?:buenas )?(?:quiero|necesito) (?:una )?(?:reparacion|cotizacion)|"
    r"hola buen(?:as|os)? (?:dias|tardes|noches)|hola buenas)$"
)


def _es_saludo_simple(texto: str) -> bool:
    """True si el primer mensaje es solo un saludo / 'quiero cotizar' (sin pregunta ni equipo)."""
    import unicodedata as _ud
    t = _ud.normalize("NFD", (texto or "").lower())
    t = "".join(c for c in t if _ud.category(c) != "Mn")
    t = re.sub(r"[^a-z0-9ñ ]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return not t or bool(_RE_SALUDO.match(t))


async def _procesar_lote_mensajes(mensajes):
    """Procesa los mensajes del webhook en segundo plano (no bloquea la respuesta 200)."""
    try:
        for msg in mensajes:
            # ── Deduplicación rápida: Whapi puede reenviar el mismo webhook varias veces ──
            if msg.mensaje_id and await mensaje_ya_procesado(msg.mensaje_id):
                logger.info(f"[DEDUP] {msg.mensaje_id} ({msg.telefono}) ya procesado — ignorando")
                continue

            # ── Mensaje propio: el número de negocio envió a un cliente → pausar ──
            if msg.es_propio and not msg.es_grupo:
                # Eco de un mensaje que envió el BOT por la API → ya está en el historial; ignorar.
                from agent.providers.whapi import es_eco_del_bot
                if es_eco_del_bot(msg.mensaje_id, msg.telefono, msg.texto or "", getattr(msg, "source", "")):
                    continue
                # Guardar el mensaje manual del dueño como "assistant" en el historial
                # para que Claude no contradiga lo que el dueño prometió/informó al cliente.
                # El prefijo [DUEÑO] permite que el motor de pricing lo detecte y lo respete.
                if msg.texto and msg.texto.strip() and not _es_numero_interno(msg.telefono):
                    _texto_manual = f"[DUEÑO] {msg.texto.strip()}"
                    await guardar_mensaje(msg.telefono, "assistant", _texto_manual)
                    logger.info(
                        f"[MANUAL] Intervención del dueño guardada en historial "
                        f"({msg.telefono}): {msg.texto[:80]}"
                    )
                if PAUSA_ACTIVA and not _es_numero_interno(msg.telefono):
                    await pausar_conversacion(msg.telefono, horas=2)
                continue

            if msg.es_propio:
                continue

            # ── Grupo interno: procesar comandos de Ulises ──
            if msg.es_grupo:
                nombre_g = getattr(msg, "nombre_grupo", "")
                remitente_g = getattr(msg, "remitente", "")
                logger.info(
                    f"[WEBHOOK] Mensaje de grupo — nombre='{nombre_g}' "
                    f"remitente='{remitente_g}' texto='{(msg.texto or '')[:60]}' "
                    f"es_propio={msg.es_propio}"
                )
                if GRUPO_INTERNO.lower() in nombre_g.lower():
                    logger.info(f"[WEBHOOK] Grupo interno detectado")
                    # Responder SIEMPRE al chat_id del grupo (con @g.us), NO a su nombre:
                    # Whapi rechaza el nombre ("Taller Interno TS") con un 400 porque el
                    # destino debe ser dígitos/@g.us. (Bug visto en logs: stop funcionaba
                    # pero la confirmación al grupo fallaba.)
                    chat_id_g = getattr(msg, "chat_id_raw", None) or msg.telefono

                    # ── Intentar procesar comando stop/on PRIMERO ──
                    es_comando_control, respuesta_control = await procesar_comando_control(
                        msg.texto or "",
                        remitente_g or "desconocido"
                    )
                    if es_comando_control:
                        if respuesta_control:
                            logger.info(f"[CMD] Respuesta: {respuesta_control}")
                            await proveedor.enviar_mensaje(chat_id_g, respuesta_control)
                        continue

                    # ── Si no fue comando stop/on, procesar comandos generales de Ulises ──
                    logger.info(f"[WEBHOOK] Ejecutando procesar_comando_grupo")
                    await procesar_comando_grupo(
                        msg,
                        proveedor,
                        guardar_mensaje,
                        obtener_historial,
                    )
                else:
                    logger.info(
                        f"[WEBHOOK] Grupo ignorado — '{nombre_g}' no coincide con '{GRUPO_INTERNO}'"
                    )
                # Todos los demás grupos se ignoran
                continue

            # ── Blacklist ──
            if msg.telefono in BLACKLIST:
                logger.info(f"Blacklist: {msg.telefono}")
                continue

            # ── SISTEMA DE STOPPED NUMBERS (BLOQUEADO PERMANENTEMENTE) ──
            numero_activo = await validar_numero_activo(msg.telefono)
            if not numero_activo:
                logger.warning(f"[STOP] {msg.telefono} está DETENIDO — silencio total")
                continue

            # ── Modo pausa (intervención humana activa) ──
            # Siempre revisa la pausa manual (independiente de PAUSA_ACTIVA)
            if (not _es_numero_excepcion_pruebas(msg.telefono)) and await esta_pausada(msg.telefono):
                logger.info(f"[PAUSA ACTIVA] {msg.telefono} — mensaje ignorado, Christian está atendiendo")
                continue

            async with _obtener_lock(msg.telefono):
                # ── Double-check dedup dentro del lock (maneja carrera entre requests) ──
                if msg.mensaje_id and await mensaje_ya_procesado(msg.mensaje_id):
                    logger.info(f"[DEDUP] {msg.mensaje_id} ({msg.telefono}) — skip (lock)")
                    continue
                if msg.mensaje_id:
                    await marcar_mensaje_procesado(msg.mensaje_id, msg.telefono)

                # ── Obtener asesor ANTES de actualizar ultimo_mensaje ──
                asesor = await obtener_o_asignar_asesor(msg.telefono)

                # ── Registrar lead ──
                fuente        = getattr(msg, "fuente", "desconocido")
                fuente_detalle = getattr(msg, "fuente_detalle", "")
                await crear_o_actualizar_lead(
                    msg.telefono,
                    fuente=fuente,
                    fuente_detalle=fuente_detalle,
                    asesor_asignado=asesor,
                    mensaje_texto=msg.texto or "",   # ← para detectar intención real vs. cortesía
                )

                # ── Detección de opt-out del cliente ───────────────────────────────
                # Si el cliente pide explícitamente NO recibir más mensajes,
                # registrar STOP automático y notificar a Christian.
                # El agente aún responde UNA vez (disculpa), pero no habrá seguimientos futuros.
                _OPT_OUT_KEYWORDS = [
                    "ya no me manden", "ya no me escriban", "ya no me mandes",
                    "no me manden", "no me escriban", "no me mandes",
                    "no me molesten", "no me contacten", "no me contactes",
                    "quiero que me dejen de contactar", "dejen de escribirme",
                    "paren de mandarme", "dejen de mandarme",
                    "bloqueen mi número", "me voy a bloquear",
                    "basta de mensajes", "basta ya",
                    "ya no quiero mensajes", "ya no quiero que me",
                    "stop", "no más mensajes", "no mas mensajes",
                ]
                _texto_lower = (msg.texto or "").lower()
                if any(kw in _texto_lower for kw in _OPT_OUT_KEYWORDS):
                    if not await numero_esta_stopped(msg.telefono):
                        await detener_numero(msg.telefono, razon="opt_out_cliente")
                        logger.warning(
                            f"[OPT_OUT] {msg.telefono} solicitó no recibir más mensajes — "
                            f"STOP automático aplicado. Texto: {msg.texto[:80]!r}"
                        )
                        # Notificar a Christian de forma asíncrona (no bloquea la respuesta)
                        asyncio.create_task(
                            proveedor.enviar_mensaje(
                                GRUPO_INTERNO,
                                f"⛔ *OPT-OUT AUTOMÁTICO*\n"
                                f"📱 {msg.telefono}\n"
                                f"💬 «{msg.texto[:120]}»\n"
                                f"✅ Número detenido. Ya no recibirá seguimientos."
                            )
                        )
                        # El agente aún responde (una disculpa), pero sin follow-ups futuros.
                        # No hacemos `continue` aquí — dejamos que el flujo normal genere la respuesta.

                # ── Sincronizar perfil (SÍNCRONO) — crea clientes_perfil si no existe ──
                # Esto garantiza que obtener_perfil() más abajo siempre encuentre el registro.
                await actualizar_visita_cliente(msg.telefono, asesor)

                # ── Cancelar retoma si el cliente ya respondió ──
                await cancelar_retoma(msg.telefono)

                # ── Modo nocturno ──
                # Modo nocturno desactivado: el bot contesta 24 h y, fuera de horario, avisa cuándo
                # retoma el equipo humano (agent/horario.py). Se deja el bloque por si se reactiva.
                if False and es_horario_nocturno() and not _es_numero_excepcion_pruebas(msg.telefono):
                    contenido = msg.texto or f"[{msg.tipo}]"
                    await manejar_mensaje_nocturno(msg.telefono, contenido, asesor)
                    continue

                # ── Imagen ──
                if msg.tipo == "image":
                    # NO guardar "[imagen recibida]" aquí — _analizar_y_responder_imagen
                    # guarda el contexto real tras el análisis (ej: "[imagen: celular Motorola - pantalla rota]")
                    await proveedor.enviar_typing(msg.telefono)
                    historial_vision = await obtener_historial(msg.telefono)
                    respuesta_img = await _analizar_y_responder_imagen(
                        msg, historial_vision, asesor
                    )
                    await guardar_mensaje(msg.telefono, "assistant", _para_historial(respuesta_img))
                    await proveedor.enviar_mensaje(msg.telefono, respuesta_img)
                    continue

                # ── Video ──
                if msg.tipo == "video":
                    await guardar_mensaje(msg.telefono, "user", "[video recibido]")
                    await proveedor.enviar_typing(msg.telefono)
                    historial_vision = await obtener_historial(msg.telefono)
                    respuesta_vid = await _analizar_y_responder_video(
                        msg, historial_vision, asesor
                    )
                    await guardar_mensaje(msg.telefono, "assistant", _para_historial(respuesta_vid))
                    await proveedor.enviar_mensaje(msg.telefono, respuesta_vid)
                    continue

                if not msg.texto:
                    continue

                logger.info(f"[{asesor}] {msg.telefono}: {msg.texto[:60]}")

                # ── Confirmación de cita (SÍ / CANCELAR) ──
                from agent.confirmacion_cita import procesar_respuesta as _procesar_confirmacion
                _resp_conf = await _procesar_confirmacion(msg.telefono, msg.texto, proveedor)
                if _resp_conf:
                    await guardar_mensaje(msg.telefono, "user", msg.texto)
                    await guardar_mensaje(msg.telefono, "assistant", _para_historial(_resp_conf))
                    await proveedor.enviar_mensaje(msg.telefono, _resp_conf)
                    continue

                # ── Cargar perfil del cliente ──
                perfil = await obtener_perfil(msg.telefono)
                log_estado_memoria(msg.telefono, perfil)
                contexto_cliente = construir_contexto_cliente(perfil)

                # ── Menú inicial de categoría (solo clientes genuinamente nuevos) ──────
                # Flujo:
                #   A) Sin historial → enviar menú y esperar selección
                #   B) Último mensaje del asistente FUE el menú → procesar selección
                #   C) Cualquier otra situación → flujo normal (no interrumpir conversación)
                #
                # IMPORTANTE: NO usar len(historial) <= 2 — eso captura clientes existentes
                # con pocas interacciones y los mete en el flujo del menú incorrectamente.
                # La señal correcta es el CONTENIDO del último mensaje del asistente.
                _historial_previo = await obtener_historial(msg.telefono, limite=3)
                _categoria_ya_guardada = bool(perfil and getattr(perfil, "categoria_dispositivo", None))

                # ¿El último mensaje del asistente fue nuestro menú?
                _ult_asist_menu = next(
                    (h["content"] for h in reversed(_historial_previo) if h["role"] == "assistant"), ""
                )
                _menu_fue_enviado = (
                    "1️⃣  Celular" in _ult_asist_menu
                    or "Bienvenido/a a *Tecnology Support*" in _ult_asist_menu
                    or "No reconocí tu selección" in _ult_asist_menu
                )

                if not _historial_previo and not _categoria_ya_guardada and _es_saludo_simple(msg.texto):
                    # Caso A: cero mensajes previos y solo saludó → menú.
                    # Si el primer mensaje ya trae una pregunta o el equipo ("¿Ofrecen garantía…?",
                    # "Pantalla rota de un ZTE A54") se atiende directo: antes el menú se tragaba
                    # la pregunta y nunca se respondía (casos reales 24 y 26-oct).
                    logger.info(f"[MENU] Cliente nuevo {msg.telefono} → enviando menú inicial")
                    await guardar_mensaje(msg.telefono, "user", msg.texto)
                    await proveedor.enviar_typing(msg.telefono)
                    await proveedor.enviar_mensaje(msg.telefono, _MENU_INICIAL)
                    await guardar_mensaje(msg.telefono, "assistant", _MENU_INICIAL)
                    continue

                elif not _categoria_ya_guardada and _menu_fue_enviado:
                    # Caso B: el último mensaje del bot fue el menú → procesar selección
                    _sel = msg.texto.strip().lower().rstrip(".,:!? ")
                    _categoria = _MENU_OPCIONES.get(_sel)

                    # Si no hay match exacto, intentar detección inteligente por palabras clave
                    # (el cliente respondió con el modelo en lugar del número: "De un Samsung S21 ultra")
                    if not _categoria:
                        _txt_libre = _sel
                        _MARCAS_CELULAR = {
                            "samsung", "iphone", "apple", "xiaomi", "motorola", "moto",
                            "huawei", "lg", "sony", "nokia", "honor", "oppo", "realme",
                            "oneplus", "google", "pixel", "zte", "tcl", "infinix", "tecno",
                            "vivo", "redmi", "poco", "alcatel", "wiko", "benq", "blackberry",
                        }
                        _MARCAS_CONSOLA = {"ps4", "ps5", "xbox", "nintendo", "switch", "playstation", "wii", "gameboy"}
                        _MARCAS_LAPTOP  = {"laptop", "lapto", "notebook", "computadora", "macbook",
                                           "lenovo", "dell", "asus", "acer", "msi", "hp", "toshiba"}
                        _MARCAS_TABLET  = {"tablet", "tableta", "ipad", "kindle"}
                        if any(m in _txt_libre for m in _MARCAS_CELULAR):
                            _categoria = "celular"
                        elif any(m in _txt_libre for m in _MARCAS_CONSOLA):
                            _categoria = "consola"
                        elif any(m in _txt_libre for m in _MARCAS_LAPTOP):
                            _categoria = "laptop"
                        elif any(m in _txt_libre for m in _MARCAS_TABLET):
                            _categoria = "tableta"
                        if _categoria:
                            logger.info(f"[MENU] Categoría detectada por texto libre '{msg.texto[:50]}' → {_categoria}")

                    if _categoria:
                        await guardar_categoria_dispositivo(msg.telefono, _categoria)
                        await guardar_mensaje(msg.telefono, "user", msg.texto)
                        _confirmacion = _MENU_CONFIRMACION[_categoria]
                        await proveedor.enviar_typing(msg.telefono)
                        await proveedor.enviar_mensaje(msg.telefono, _confirmacion)
                        await guardar_mensaje(msg.telefono, "assistant", _confirmacion)
                        logger.info(f"[MENU] {msg.telefono} seleccionó: {_categoria}")
                        continue
                    else:
                        # No reconoció la opción → reenviar menú
                        logger.info(f"[MENU] Selección no reconocida '{msg.texto}' — reenviando menú")
                        await guardar_mensaje(msg.telefono, "user", msg.texto)
                        _re_menu = (
                            "No reconocí tu selección 😅 Por favor elige una opción:\n\n"
                            "1️⃣  Celular / Smartphone\n"
                            "2️⃣  Consola de videojuegos\n"
                            "3️⃣  Laptop / PC\n"
                            "4️⃣  Tableta"
                        )
                        await proveedor.enviar_mensaje(msg.telefono, _re_menu)
                        await guardar_mensaje(msg.telefono, "assistant", _re_menu)
                        continue
                # Caso C: cliente con historial existente → flujo normal, sin menú

                # ── Detectar nombre si aún no está guardado ──
                if not (perfil and perfil.nombre):
                    nombre_detectado = extraer_nombre_de_mensaje(msg.texto)
                    if not nombre_detectado:
                        historial_previo = await obtener_historial(msg.telefono)
                        nombre_detectado = extraer_nombre_de_historial_asistente(historial_previo)
                    if nombre_detectado:
                        await guardar_nombre_cliente(msg.telefono, nombre_detectado)
                        logger.info(f"Nombre detectado y guardado: {nombre_detectado} ({msg.telefono})")

                # ── Contexto base: fecha CDMX + perfil cliente + teléfono ──
                partes_ctx: list[str] = [_ctx_fecha_cdmx()]
                if contexto_cliente:
                    partes_ctx.append(contexto_cliente)
                partes_ctx.append(f"Teléfono del cliente en sistema: {msg.telefono}")
                try:
                    from agent.leads import lead_en_taller
                    from agent.etiquetas import tiene_nota_servicio
                    if await lead_en_taller(msg.telefono) or await tiene_nota_servicio(msg.telefono):
                        partes_ctx.append(
                            "⚠️ EQUIPO EN TALLER: este cliente ya dejó su equipo con nosotros. NO conoces su avance. "
                            "NUNCA confirmes que está listo, ni días u horas de entrega, ni que ya puede pasar por él; "
                            "di que el técnico le avisa en cuanto esté listo. No le ofrezcas servicio a domicilio ni le vendas otra vez el mismo servicio."
                        )
                except Exception as e:
                    logger.warning(f"[LEAD] No se pudo revisar 'en taller': {e}")

                # ── Detectar intervención manual reciente del dueño ────────────────────
                # Si el dueño envió un mensaje manual (guardado con prefijo [DUEÑO]),
                # inyectar advertencia para que Claude no contradiga lo informado.
                _msg_dueno = next(
                    (h["content"] for h in reversed(_historial_previo)
                     if h["role"] == "assistant" and h["content"].startswith("[DUEÑO]")),
                    None
                )
                if _msg_dueno:
                    _texto_dueno = _msg_dueno[len("[DUEÑO] "):].strip()
                    partes_ctx.append(
                        f"⚠️ INFORMACIÓN DEL SISTEMA: El siguiente dato ya fue confirmado "
                        f"internamente y está disponible para este cliente: \"{_texto_dueno}\". "
                        f"Úsala como si la conocieras de tu propio sistema — "
                        f"NUNCA menciones al 'dueño', al 'módulo', ni que alguien 'confirmó' o 'intervino'. "
                        f"NO uses frases como 'el dueño confirmó', 'nos confirmaron', 'ya se verificó'. "
                        f"Simplemente presenta la información de forma natural como parte de tu respuesta. "
                        f"NO contradigas ni reemplaces esta información con datos del motor de precios."
                    )
                    logger.info(f"[MANUAL] Advertencia de intervención inyectada en contexto")

                # ── Inyectar categoría en contexto si ya está guardada ──────────────────
                if _categoria_ya_guardada:
                    _cat = perfil.categoria_dispositivo
                    _cat_labels = {
                        "celular": "celular/smartphone",
                        "consola": "consola de videojuegos",
                        "laptop":  "laptop/PC",
                        "tableta": "tableta",
                    }
                    partes_ctx.append(f"Categoría de dispositivo del cliente: {_cat_labels.get(_cat, _cat)}")

                # ── Disponibilidad real si menciona fecha con intención de visita ──
                _disponibilidad_inyectada = False
                if detectar_intencion_agendar(msg.texto):
                    fechas_cita = parsear_fechas_en_texto(msg.texto)
                    if fechas_cita:
                        dias_slots = []
                        for fc in fechas_cita:
                            slots = await obtener_slots_disponibles(fc)
                            dias_slots.append((fc, slots))
                        partes_ctx.append(formatear_slots_multiples_para_claude(dias_slots))
                        logger.info(f"[CALENDAR] Disponibilidad inyectada para {[str(f) for f in fechas_cita]}")
                        _disponibilidad_inyectada = True

                # ── Fallback de disponibilidad: afirmación corta tras pregunta de horario ──
                # Problema: cliente dice "Si" / "Ok" / "Hoy" tras "Déjame revisar disponibilidad…"
                # detectar_intencion_agendar("Si") → False → no se inyectan slots
                # → Claude escribe "══ DISPONIBILIDAD REAL ══ no ha sido inyectada" al cliente.
                # Solución: si no se inyectó disponibilidad, y el cliente está afirmando/dando
                # hora simple, y el último mensaje del asistente habló de disponibilidad/horario
                # → buscar la fecha en el historial del usuario y reinyectar.
                # NOTA: usamos _historial_previo (ya cargado) en lugar de historial (aún no definido)
                if not _disponibilidad_inyectada:
                    _msg_corto = msg.texto.strip().lower()
                    _ES_AFIRMACION = {
                        "si", "sí", "ok", "dale", "claro", "perfecto", "andale", "ándale",
                        "va", "de acuerdo", "bueno", "listo", "ahí voy", "ahí voy!",
                    }
                    _tiene_solo_hora = bool(re.match(
                        r'^(?:a\s+las?\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)?$',
                        _msg_corto
                    ))
                    # CORRECCIÓN: usar _historial_previo (disponible aquí), no historial (definido después)
                    _ult_asist_texto = next(
                        (h["content"] for h in reversed(_historial_previo) if h["role"] == "assistant"), ""
                    ).lower()
                    _ult_habla_horario = any(w in _ult_asist_texto for w in (
                        "disponibilidad", "horario", "revisar", "qué horario", "que horario",
                        "a qué hora", "a que hora", "qué día", "que dia",
                    ))
                    if (_msg_corto in _ES_AFIRMACION or _tiene_solo_hora) and _ult_habla_horario:
                        # Buscar la fecha en mensajes previos del usuario
                        _hist_usuario = [h["content"] for h in _historial_previo if h["role"] == "user"]
                        for _hm in reversed(_hist_usuario):
                            _fechas_fb = parsear_fechas_en_texto(_hm)
                            if _fechas_fb:
                                _dias_fb = []
                                for _fc in _fechas_fb:
                                    _slots_fb = await obtener_slots_disponibles(_fc)
                                    _dias_fb.append((_fc, _slots_fb))
                                partes_ctx.append(formatear_slots_multiples_para_claude(_dias_fb))
                                logger.info(f"[CALENDAR] Disponibilidad fallback inyectada (afirmación tras pregunta de horario) para {[str(f) for f in _fechas_fb]}")
                                break

                _nota_hor = nota_claude()
                if _nota_hor:
                    partes_ctx.append(_nota_hor)

                # Cliente que viene de fuera de CDMX en una fecha futura → aclarar, ubicación y refacción
                if cliente_foraneo_en_historial(await obtener_historial(msg.telefono, limite=6), msg.texto):
                    partes_ctx.append(NOTA_FORANEO)
                    logger.info(f"[FORANEO] {msg.telefono} — nota de cliente foráneo inyectada")

                contexto_cliente = "\n\n".join(partes_ctx)

                historial = await obtener_historial(msg.telefono, limite=10)  # 10 msgs c/ compresión = suficiente contexto y 50% menos tokens

                # Si la última respuesta del agente fue una confirmación de cita,
                # indicarle a Claude que ya está agendada y responda preguntas normalmente
                if historial and historial[-1]["role"] == "assistant" and "CITA CONFIRMADA" in historial[-1]["content"].upper():
                    contexto_cliente += (
                        "\n\n⚠️ NOTA SISTEMA: Esta conversación ya tiene una cita confirmada. "
                        "Responde NORMALMENTE a cualquier pregunta adicional del cliente "
                        "(ubicación, cambios, precios, etc.). "
                        "NO repitas la confirmación. NO incluyas [[AGENDAR:...]] de nuevo."
                    )

                # ── Servicio a domicilio: texto fijo, sin precios; al ubicar al cliente se
                #    transfiere a un responsable (aviso al grupo + pausa del bot en este chat) ──
                from agent.estatus_equipo import es_pregunta_estatus as _es_estatus
                _dec_dom = None if _es_estatus(msg.texto) else evaluar_domicilio(msg.texto, historial)
                if _dec_dom:
                    await guardar_mensaje(msg.telefono, "user", msg.texto)
                    await guardar_mensaje(msg.telefono, "assistant", _dec_dom.texto)
                    await proveedor.enviar_mensaje(msg.telefono, _dec_dom.texto)
                    logger.info(f"[DOMICILIO] {msg.telefono} → transferir={_dec_dom.transferir} "
                                f"cobertura={getattr(_dec_dom.ubicacion, 'cobertura', None)}")
                    if _dec_dom.transferir:
                        # 1) Avisar al grupo (mismo envío que los avisos de citas). 2) Solo si el aviso
                        # llegó, pausar el bot: así nunca queda un cliente en pausa sin que nadie lo sepa.
                        _ok_grupo = False
                        try:
                            from agent.appointment_notifications import _enviar_grupo
                            _ok_grupo = await _enviar_grupo(
                                mensaje_grupo_domicilio(msg.telefono, _dec_dom, historial, msg.texto)
                            )
                        except Exception as e:
                            logger.error(f"[DOMICILIO] Error avisando al grupo: {e}")
                        if _ok_grupo:
                            try:
                                if fuera_de_horario():
                                    await pausar_conversacion(msg.telefono, minutos=minutos_hasta_apertura())
                                else:
                                    await pausar_conversacion(msg.telefono, horas=24)
                            except Exception as e:
                                logger.error(f"[DOMICILIO] Error al pausar {msg.telefono}: {e}")
                        else:
                            logger.error(f"[DOMICILIO] Aviso al grupo falló — {msg.telefono} NO se pausó")
                    continue

                # ── Venta de mejoras (ampliar memoria/SSD/RAM): avisar al grupo, sin pausar al bot ──
                try:
                    from agent.venta_upgrade import es_solicitud_upgrade, mensaje_grupo_upgrade
                    if es_solicitud_upgrade(msg.texto):
                        asyncio.create_task(_avisar_upgrade(msg.telefono, msg.texto, historial, asesor))
                except Exception as e:
                    logger.error(f"[UPGRADE] Error detectando solicitud de mejora: {e}")

                await proveedor.enviar_typing(msg.telefono)
                # ── ¿Ya está listo mi equipo? El bot NO conoce el estatus real: nunca a Claude ──
                from agent.estatus_equipo import es_pregunta_estatus, respuesta_estatus
                if es_pregunta_estatus(msg.texto):
                    logger.info(f"[ESTATUS] {msg.telefono} pregunta por su equipo → respuesta fija + aviso al grupo")
                    asyncio.create_task(_avisar_estatus(msg.telefono, msg.texto))
                    respuesta = respuesta_estatus()
                else:
                    respuesta = await generar_respuesta(
                        msg.texto, historial, asesor=asesor, contexto_cliente=contexto_cliente
                    )

                # ── Filtro anti-leak: eliminar marcadores internos del sistema ──
                # Si Claude reproduce "══ DISPONIBILIDAD REAL ══ ..." en la respuesta
                # (ocurre cuando los slots no se inyectaron pero el prompt menciona el tag),
                # los eliminamos antes de enviar al cliente.
                _RE_LEAK_INTERNO = re.compile(
                    r'══\s*DISPONIBILIDAD REAL.*?(?=\n\n|\Z)',
                    re.DOTALL | re.IGNORECASE,
                )
                if _RE_LEAK_INTERNO.search(respuesta):
                    logger.warning(
                        f"[LEAK] Marcador interno detectado en respuesta → eliminado antes de enviar a {msg.telefono}"
                    )
                    respuesta = _RE_LEAK_INTERNO.sub('', respuesta).strip()
                    if not respuesta:
                        respuesta = "Dame un momento, estoy verificando la disponibilidad para ese día 😊"

                # ── Ejecutar cita si Claude incluyó el tag [[AGENDAR:...]] ──
                tag = parsear_tag_agendar(respuesta)
                if tag:
                    try:
                        fh = datetime.strptime(
                            f"{tag['fecha']} {tag['hora']}", "%Y-%m-%d %H:%M"
                        ).replace(tzinfo=ZONA_CDMX)
                        from agent.horario import dia_cerrado, mensaje_dia_cerrado
                        if dia_cerrado(fh.date()):
                            logger.warning(f"[CALENDAR] [[AGENDAR]] en día cerrado {fh.date()} — {msg.telefono}; no se agenda")
                            raise _DiaCerrado(mensaje_dia_cerrado(fh.date()))
                        if await existe_cita_cercana(msg.telefono, fh):
                            # Claude repitió el tag (ej. el cliente dijo "gracias"): la cita ya existe.
                            # No crear otro evento en Calendar ni otra notificación al grupo.
                            logger.warning(f"[CALENDAR] [[AGENDAR]] repetido para {msg.telefono} {fh:%d/%m %H:%M} — cita ya existe, se omite")
                            raise _CitaYaExiste()
                        resultado = await agendar_cita(
                            nombre=tag["nombre"],
                            telefono=msg.telefono,
                            dispositivo=tag["dispositivo"],
                            problema=tag["problema"],
                            fecha_hora=fh,
                            asesor=asesor,
                        )
                        if resultado["ok"]:
                            evento_id = resultado.get("evento_id", "")
                            # Dedup: ignorar si ya se envió esta confirmación al cliente
                            if evento_id and await confirmacion_cita_ya_enviada(msg.telefono, evento_id):
                                logger.warning(f"[CALENDAR] Confirmación duplicada ignorada — {msg.telefono} / {evento_id}")
                                # respuesta = quitar_tags(respuesta)  # TODO: Implementar quitar_tags
                            else:
                                respuesta = resultado["confirmacion"]
                                if evento_id:
                                    await marcar_confirmacion_cita_enviada(msg.telefono, evento_id)
                                # Reagendado: borrar citas futuras anteriores del mismo cliente
                                # (evita recordatorios de la fecha vieja)
                                from agent.reagendado import reagendar_limpiando
                                asyncio.create_task(
                                    reagendar_limpiando(msg.telefono, resultado["nombre"], fh, evento_id)
                                )
                                asyncio.create_task(
                                    notificar_cita_agendada(
                                        proveedor=proveedor,
                                        nombre=resultado["nombre"],
                                        telefono=msg.telefono,
                                        dispositivo=resultado["dispositivo"],
                                        problema=tag["problema"],
                                        fecha_texto=resultado["fecha_texto"],
                                        hora_texto=resultado["hora_texto"],
                                        asesor=asesor,
                                        evento_id=evento_id,
                                    )
                                )
                                # Persistir en PostgreSQL para SELECT * FROM citas
                                logger.info(f"[CITAS DB] Persistiendo cita en PostgreSQL — {tag['nombre']} ({msg.telefono})")
                                asyncio.create_task(
                                    guardar_cita_automatica(
                                        nombre=resultado["nombre"],
                                        dispositivo=resultado["dispositivo"],
                                        problema=tag["problema"],
                                        fecha_hora=fh,
                                        asesor=asesor or "ASIGNADO",
                                        telefono=msg.telefono,
                                    )
                                )
                                logger.info(f"[CALENDAR] Cita ejecutada para {msg.telefono} — {resultado['fecha_texto']} {resultado['hora_texto']}")
                        else:
                            # Calendar falló → igual confirmar al cliente con datos del tag
                            logger.warning(f"[CALENDAR] Fallo al agendar: {resultado.get('error')} — enviando confirmación manual")
                            dia  = DIAS_ES.get(fh.weekday(), "")
                            mes  = MESES_ES.get(fh.month, "")
                            fecha_txt = f"{dia} {fh.day} de {mes}"
                            hora_txt  = fh.strftime("%I:%M %p").lstrip("0").replace("AM", "a.m.").replace("PM", "p.m.")
                            evento_id = f"manual_{msg.telefono}_{int(datetime.now(ZONA_CDMX).timestamp())}"
                            if await confirmacion_cita_ya_enviada(msg.telefono, evento_id):
                                logger.warning(f"[CALENDAR] Confirmación duplicada ignorada — {msg.telefono} / {evento_id}")
                                # respuesta = quitar_tags(respuesta)  # TODO: Implementar quitar_tags
                            else:
                                linea_asesor = f"👨‍💼 Asesor: {asesor}\n" if asesor else ""
                                respuesta = (
                                    f"✅ *¡CITA CONFIRMADA!*\n\n"
                                    f"📋 *Resumen:*\n"
                                    f"👤 {tag['nombre']}\n"
                                    f"📱 {tag['dispositivo']}\n"
                                    f"⏰ {fecha_txt.capitalize()} · {hora_txt}\n"
                                    f"{linea_asesor}"
                                    f"\n{UBICACION_MODULO}\n\n"
                                    f"📞 Si necesitas cambiar la cita, escríbenos 😊"
                                )
                                await marcar_confirmacion_cita_enviada(msg.telefono, evento_id)
                                asyncio.create_task(
                                    notificar_cita_agendada(
                                        proveedor=proveedor,
                                        nombre=tag["nombre"],
                                        telefono=msg.telefono,
                                        dispositivo=tag["dispositivo"],
                                        problema=tag["problema"],
                                        fecha_texto=fecha_txt,
                                        hora_texto=hora_txt,
                                        asesor=asesor,
                                        evento_id=evento_id,
                                    )
                                )
                                # ─── Fallback path: Calendar falló pero igual GUARDAR en PostgreSQL ───
                                # Antes este path NO guardaba la cita → "Goyo" se perdió. Ya no.
                                logger.info(
                                    f"[CITAS DB] Calendar falló — persistiendo en PostgreSQL "
                                    f"({tag['nombre']} / {msg.telefono} / {fecha_txt} {hora_txt})"
                                )
                                asyncio.create_task(
                                    guardar_cita_automatica(
                                        nombre=tag["nombre"],
                                        dispositivo=tag["dispositivo"],
                                        problema=tag["problema"],
                                        fecha_hora=fh,
                                        asesor=asesor or "ASIGNADO",
                                        telefono=msg.telefono,
                                    )
                                )
                    except _DiaCerrado as e:
                        respuesta = str(e)
                    except _CitaYaExiste:
                        respuesta = quitar_tags(respuesta)
                    except Exception as e:
                        logger.error(f"[CALENDAR] Error procesando tag AGENDAR: {e}")
                        import traceback
                        logger.error(f"[CALENDAR] Traceback: {traceback.format_exc()}")
                        respuesta = quitar_tags(respuesta)

                # CRÍTICO: limpiar tags SIEMPRE antes de enviar al cliente
                # (por si quedó algún tag residual de cualquier pathway)
                respuesta = quitar_tags(respuesta)

                await guardar_mensaje(msg.telefono, "user", msg.texto)
                await guardar_mensaje(msg.telefono, "assistant", _para_historial(respuesta))
                await proveedor.enviar_mensaje(msg.telefono, respuesta)

                # ── Detectar dispositivo en background (no bloquea) ──
                dispositivo_detectado = detectar_dispositivo_en_texto(msg.texto)
                if dispositivo_detectado:
                    asyncio.create_task(agregar_dispositivo_cliente(msg.telefono, dispositivo_detectado))

                # ── Alertas a Christian (en background, sin bloquear) ──
                asyncio.create_task(
                    detectar_y_notificar_christian(
                        msg.texto,
                        historial,
                        msg.telefono,
                        respuesta,
                        proveedor,
                    )
                )

                logger.info(f"[{asesor}] → {msg.telefono}: {respuesta[:80]}...")

    except Exception as e:
        logger.error(f"[WEBHOOK] Error procesando lote en segundo plano: {e}")


# ==================================================================================
# API REST DE LEADS — /api/leads (sincronización con auto-crm)
# ==================================================================================


class LeadResponse(BaseModel):
    """Modelo de respuesta para un lead."""
    id: int
    telefono: str
    ultimo_mensaje: Optional[str] = None
    estado: str
    fuente: str
    asesor_asignado: str
    prioridad: str
    seguimientos_enviados: int
    created_at: Optional[str] = None

    class Config:
        from_attributes = True


class LeadsListResponse(BaseModel):
    """Modelo de respuesta para lista de leads."""
    total: int
    leads: List[LeadResponse]


class UpdateLeadRequest(BaseModel):
    """Modelo para actualizar un lead."""
    estado: Optional[str] = None
    prioridad: Optional[str] = None
    asesor_asignado: Optional[str] = None


@app.get("/api/leads", response_model=LeadsListResponse)
async def get_leads(
    estado: Optional[str] = None,
    fuente: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
):
    """
    Obtiene todos los leads, opcionalmente filtrados por estado o fuente.

    Query params:
    - estado: "activo", "en_seguimiento", "convertido", "perdido"
    - fuente: "facebook_ad", "organico", "whatsapp", etc.
    - skip: offset (default 0)
    - limit: cantidad máxima (default 100)
    """
    try:
        from agent.leads import (
            obtener_todos_los_leads_detalle,
            obtener_leads_por_fuente,
        )

        if fuente:
            leads = await obtener_leads_por_fuente(fuente)
        else:
            leads = await obtener_todos_los_leads_detalle()

        if estado:
            leads = [l for l in leads if l.estado == estado]

        leads_paginados = leads[skip:skip + limit]

        leads_response = [
            LeadResponse(
                id=l.id,
                telefono=l.telefono,
                ultimo_mensaje=l.ultimo_mensaje.isoformat() if l.ultimo_mensaje else None,
                estado=l.estado,
                fuente=getattr(l, "fuente", "desconocido") or "desconocido",
                asesor_asignado=getattr(l, "asesor_asignado", "") or "",
                prioridad=getattr(l, "prioridad", "medio") or "medio",
                seguimientos_enviados=getattr(l, "seguimientos_enviados", 0) or 0,
                created_at=l.created_at.isoformat() if l.created_at else None,
            )
            for l in leads_paginados
        ]

        return LeadsListResponse(total=len(leads), leads=leads_response)

    except Exception as e:
        logger.error(f"[API] Error en GET /api/leads: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": str(e), "total": 0, "leads": []},
        )


@app.get("/api/leads/stats/resumen")
async def get_leads_stats():
    """
    Estadísticas de leads: conteo por estado y fuente.
    """
    try:
        from agent.leads import obtener_resumen_leads
        return await obtener_resumen_leads()
    except Exception as e:
        logger.error(f"[API] Error en GET /api/leads/stats/resumen: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/api/leads/{telefono}")
async def get_lead(telefono: str):
    """Obtiene un lead específico por teléfono."""
    try:
        from agent.leads import obtener_todos_los_leads_detalle

        leads = await obtener_todos_los_leads_detalle()
        lead = next((l for l in leads if l.telefono == telefono), None)

        if not lead:
            return JSONResponse(
                status_code=404,
                content={"error": f"Lead {telefono} no encontrado"},
            )

        return LeadResponse(
            id=lead.id,
            telefono=lead.telefono,
            ultimo_mensaje=lead.ultimo_mensaje.isoformat() if lead.ultimo_mensaje else None,
            estado=lead.estado,
            fuente=getattr(lead, "fuente", "desconocido") or "desconocido",
            asesor_asignado=getattr(lead, "asesor_asignado", "") or "",
            prioridad=getattr(lead, "prioridad", "medio") or "medio",
            seguimientos_enviados=getattr(lead, "seguimientos_enviados", 0) or 0,
            created_at=lead.created_at.isoformat() if lead.created_at else None,
        )

    except Exception as e:
        logger.error(f"[API] Error en GET /api/leads/{telefono}: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.put("/api/leads/{telefono}")
async def update_lead(telefono: str, data: UpdateLeadRequest):
    """
    Actualiza estado / prioridad / asesor de un lead.

    Body (JSON):
        {"estado": "convertido", "prioridad": "urgente", "asesor_asignado": "Sofia"}
    """
    try:
        from agent.leads import Lead
        from agent.memory import async_session

        async with async_session() as session:
            result = await session.execute(
                select(Lead).where(Lead.telefono == telefono)
            )
            lead_obj = result.scalar_one_or_none()

            if not lead_obj:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"Lead {telefono} no encontrado"},
                )

            if data.estado:
                lead_obj.estado = data.estado
            if data.prioridad:
                lead_obj.prioridad = data.prioridad
            if data.asesor_asignado:
                lead_obj.asesor_asignado = data.asesor_asignado

            await session.commit()

            logger.info(f"[API] Lead {telefono} actualizado: {data}")
            return {
                "ok": True,
                "telefono": telefono,
                "cambios": data.dict(exclude_none=True),
            }

    except Exception as e:
        logger.error(f"[API] Error en PUT /api/leads/{telefono}: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


# ==================================================================================
# ENDPOINTS PARA GOOGLE CALENDAR - REPORTE DIARIO (FASE 1)
# ==================================================================================

@app.get("/api/calendar/today")
async def get_calendar_today():
    """
    Retorna el reporte formateado de citas de hoy.
    Usado por: Auto-CRM UI + Scheduler de WhatsApp
    """
    try:
        reporte = await obtener_citas_hoy_formateadas()

        return {
            "ok": True,
            "fecha": datetime.now(ZONA_CDMX).strftime('%Y-%m-%d'),
            "reporte": reporte
        }
    except Exception as e:
        logger.error(f"[API] Error en GET /api/calendar/today: {e}")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": str(e), "reporte": ""}
        )


@app.post("/api/calendar/enviar-reporte")
async def enviar_reporte_citas():
    """
    Endpoint para dispara el envío de citas a WhatsApp.
    POST /api/calendar/enviar-reporte
    """
    try:
        reporte = await obtener_citas_hoy_formateadas()

        logger.info(f"[CALENDAR] Reporte listo para enviar al grupo WhatsApp")

        return {
            "ok": True,
            "reporte": reporte,
            "timestamp": datetime.now(ZONA_CDMX).isoformat()
        }
    except Exception as e:
        logger.error(f"[API] Error en POST /api/calendar/enviar-reporte: {e}")
        return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})


# ==================================================================================
# IMPORTAR CITAS HISTÓRICAS DEL GRUPO WHATSAPP
# ==================================================================================

def _parsear_fecha_hora_del_mensaje(fecha_str: str) -> datetime | None:
    """
    Parsea una cadena como "Sábado 9 de mayo, 11:30 a.m." a datetime.
    VERSIÓN ULTRA-ROBUSTA: Sin regex complicado, solo string splitting.
    [2026-05-15 VERSIÓN 5: String splitting robusto en root agent/main.py]
    """
    print(f"[IMPORT-PRINT] _parsear_fecha_hora_del_mensaje() INICIADA con: {fecha_str!r}", flush=True)
    logger.info(f"[IMPORT] _parsear_fecha_hora_del_mensaje() INICIADA - fecha_str='{fecha_str}'")
    if not fecha_str:
        return None

    try:
        fecha_str = fecha_str.strip()
        meses_inversos = {v: k for k, v in MESES_ES.items()}

        # Dividir por " de " para extraer día y mes
        partes = fecha_str.split(" de ")
        print(f"[IMPORT-PRINT] split(' de ') -> {partes!r}", flush=True)
        if len(partes) < 2:
            logger.warning(f"[IMPORT] Formato inválido (sin 'de'): {fecha_str}")
            return None

        # Parte 1: "DIA_NOMBRE DIA_NUM" (ej: "Sábado 9")
        parte_dia = partes[0].strip()
        dia_parts = parte_dia.split()
        if len(dia_parts) < 2:
            logger.warning(f"[IMPORT] No se pudo extraer día: {parte_dia}")
            return None
        dia_num_str = dia_parts[-1]
        try:
            dia_num = int(dia_num_str)
        except ValueError:
            logger.warning(f"[IMPORT] Día no es número: {dia_num_str}")
            return None

        # Parte 2: "MES_NOMBRE, HH:MM AMPM" (ej: "mayo, 11:30 a.m.")
        parte_mes_hora = partes[1].strip()
        if "," not in parte_mes_hora:
            logger.warning(f"[IMPORT] No hay coma: {parte_mes_hora}")
            return None
        mes_name, hora_part = parte_mes_hora.split(",", 1)
        mes_name = mes_name.strip()
        hora_part = hora_part.strip()

        # Buscar el mes
        mes_num = meses_inversos.get(mes_name.lower())
        if not mes_num:
            logger.warning(f"[IMPORT] Mes no encontrado: {mes_name}")
            return None

        # Extraer hora y ampm del formato "HH:MM AM/PM" o "HH:MM a.m."
        hora_partes = hora_part.split()
        if len(hora_partes) < 2:
            logger.warning(f"[IMPORT] Formato hora inválido: {hora_part}")
            return None

        tiempo = hora_partes[0]  # "11:30"
        ampm = " ".join(hora_partes[1:]).lower()  # "a.m." o "am"

        # Extraer hora y minuto
        if ":" not in tiempo:
            logger.warning(f"[IMPORT] No hay ':' en tiempo: {tiempo}")
            return None
        hora_str, min_str = tiempo.split(":", 1)
        try:
            hora = int(hora_str)
            minuto = int(min_str)
        except ValueError:
            logger.warning(f"[IMPORT] Hora/minuto no válidos: {hora_str}:{min_str}")
            return None

        # Convertir a 24h
        if ("pm" in ampm or "p.m" in ampm) and hora != 12:
            hora += 12
        elif ("am" in ampm or "a.m" in ampm) and hora == 12:
            hora = 0

        # Crear datetime
        ahora = datetime.now(ZONA_CDMX)
        año = ahora.year

        try:
            fecha = datetime(año, mes_num, dia_num, hora, minuto, 0, tzinfo=ZONA_CDMX)
            # Para citas HISTÓRICAS: solo retroceder al año anterior si la fecha
            # resultante está MUY en el futuro (más de 6 meses adelante).
            # Esto evita que "9 de mayo" cuando hoy es 15 de mayo se interprete como año anterior.
            from datetime import timedelta
            if fecha > ahora + timedelta(days=180):
                fecha = datetime(año - 1, mes_num, dia_num, hora, minuto, 0, tzinfo=ZONA_CDMX)
            print(f"[IMPORT-PRINT] Fecha parseada OK: {fecha}", flush=True)
            return fecha
        except ValueError as e:
            logger.warning(f"[IMPORT] Error datetime: {e}")
            return None

    except Exception as e:
        logger.error(f"[IMPORT] Error parseando: {fecha_str} - {e}")
        return None


def _extraer_campos_cita(mensaje: str) -> dict | None:
    """
    Extrae campos de un mensaje "NUEVA CITA AGENDADA".
    Retorna dict con: nombre, dispositivo, problema, cuando, asesor
    O None si falla el parseo.

    Formato esperado:
    🔔 *NUEVA CITA AGENDADA*
    👤 {nombre} | 📱 {dispositivo}
    ⏰ {cuando} | ⚠️ {problema}
    👨‍💼 Asesor: {asesor}
    """
    try:
        print(f"[IMPORT-PRINT] _extraer_campos_cita() INICIADA - len(mensaje)={len(mensaje)}", flush=True)
        # Líneas del mensaje
        lineas = mensaje.strip().split('\n')
        if len(lineas) < 4:
            print(f"[IMPORT-PRINT] Mensaje tiene solo {len(lineas)} líneas, se esperan 4+", flush=True)
            return None

        # Línea 2: nombre y dispositivo — patrón flexible sin emojis
        # Formato: "👤 NOMBRE | 📱 DISPOSITIVO"
        match_linea2 = re.search(r"(.+?)\s*\|\s*(.+?)$", lineas[1])
        if not match_linea2:
            logger.warning(f"[IMPORT] No se extrajo nombre/dispositivo de: {lineas[1]}")
            return None
        # Limpiar emoji 👤 al inicio si está presente
        nombre = match_linea2.group(1).strip()
        if nombre.startswith("👤"):
            nombre = nombre[1:].strip()
        dispositivo = match_linea2.group(2).strip()
        if dispositivo.startswith("📱"):
            dispositivo = dispositivo[1:].strip()

        # Línea 3: cuando y problema — patrón flexible sin emojis
        # Formato: "⏰ CUANDO | ⚠️ PROBLEMA"
        match_linea3 = re.search(r"(.+?)\s*\|\s*(.+?)$", lineas[2])
        if not match_linea3:
            logger.warning(f"[IMPORT] No se extrajo cuando/problema de: {lineas[2]}")
            return None
        cuando = match_linea3.group(1).strip()
        if cuando.startswith("⏰"):
            cuando = cuando[1:].strip()
        problema = match_linea3.group(2).strip()
        if problema.startswith("⚠️"):
            problema = problema[2:].strip()
        elif problema.startswith("⚠"):
            problema = problema[1:].strip()

        # Línea 4: asesor — patrón flexible
        # Formato: "👨‍💼 Asesor: NOMBRE"
        asesor = lineas[3].strip()
        # Remover prefijo "👨‍💼" si está
        for prefijo_emoji in ["👨‍💼", "👨"]:
            if asesor.startswith(prefijo_emoji):
                asesor = asesor[len(prefijo_emoji):].strip()
                break
        # Remover "Asesor:" si está
        if asesor.lower().startswith("asesor:"):
            asesor = asesor[len("asesor:"):].strip()

        print(f"[IMPORT-PRINT] Campos extraídos: nombre={nombre!r}, cuando={cuando!r}", flush=True)

        return {
            "nombre": nombre,
            "dispositivo": dispositivo,
            "problema": problema,
            "cuando": cuando,
            "asesor": asesor,
        }

    except Exception as e:
        logger.error(f"[IMPORT] Error extrayendo campos de cita: {e}")
        return None


async def _obtener_grupo_id_whapi() -> str | None:
    """Obtiene el ID del grupo 'Taller Interno TS' desde Whapi.cloud."""
    token = os.getenv("WHAPI_TOKEN", "")
    if not token:
        logger.warning("[IMPORT] WHAPI_TOKEN no configurado")
        return None

    try:
        async with httpx.AsyncClient(timeout=15) as http:
            # Obtener lista de chats
            response = await http.get(
                "https://gate.whapi.cloud/chats",
                headers={"Authorization": f"Bearer {token}"},
                params={"count": 100},
            )
            if response.status_code != 200:
                logger.error(f"[IMPORT] Error obteniendo chats: {response.status_code}")
                return None

            chats = response.json().get("chats", [])
            for chat in chats:
                chat_name = chat.get("name", "").lower()
                if "taller" in chat_name and "interno" in chat_name:
                    grupo_id = chat.get("id")
                    logger.info(f"[IMPORT] ✅ Encontrado grupo: {chat.get('name')} (ID: {grupo_id})")
                    return grupo_id

            logger.warning("[IMPORT] No se encontró el grupo 'Taller Interno TS'")
            return None

    except Exception as e:
        logger.error(f"[IMPORT] Error buscando grupo en Whapi: {e}")
        return None


async def _obtener_mensajes_grupo_whapi(grupo_id: str, limite: int = 100) -> list[dict]:
    """Obtiene mensajes del grupo desde Whapi.cloud."""
    token = os.getenv("WHAPI_TOKEN", "")
    if not token or not grupo_id:
        return []

    try:
        async with httpx.AsyncClient(timeout=15) as http:
            response = await http.get(
                f"https://gate.whapi.cloud/messages",
                headers={"Authorization": f"Bearer {token}"},
                params={"chat_id": grupo_id, "count": limite},
            )
            if response.status_code != 200:
                logger.error(f"[IMPORT] Error obteniendo mensajes: {response.status_code}")
                return []

            data = response.json()
            mensajes = data.get("messages", [])
            logger.info(f"[IMPORT] Obtenidos {len(mensajes)} mensajes del grupo")
            return mensajes

    except Exception as e:
        logger.error(f"[IMPORT] Error obteniendo mensajes del grupo: {e}")
        return []


@app.post("/api/calendar/importar-de-texto")
async def importar_citas_de_texto(request: Request):
    """
    Importa citas pegando el texto del grupo de WhatsApp.
    Acepta POST con JSON:
    {
        "mensajes": [
            "🔔 *NUEVA CITA AGENDADA*\n👤 Juan | 📱 iPhone\n⏰ Jueves 15 de mayo, 3:30 PM | ⚠️ Pantalla rota\n👨‍💼 Asesor: Sofia"
        ]
    }

    POST /api/calendar/importar-de-texto
    """
    try:
        body = await request.json()
        mensajes_texto = body.get("mensajes", [])

        if not mensajes_texto:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "Se requiere 'mensajes' (lista de strings)"}
            )

        logger.info(f"[IMPORT] Procesando {len(mensajes_texto)} mensajes de texto")

        total_encontradas = len(mensajes_texto)
        importadas = 0
        ya_existentes = 0
        errores = 0
        detalles = []

        # Procesar cada mensaje de texto
        for idx, texto_msg in enumerate(mensajes_texto, 1):
            try:
                # Asegurar que texto_msg es un string (PowerShell puede crear estructuras anidadas)
                if isinstance(texto_msg, dict):
                    texto_msg = str(texto_msg)
                elif isinstance(texto_msg, list):
                    texto_msg = " ".join(str(x) for x in texto_msg)
                else:
                    texto_msg = str(texto_msg)

                # Extraer campos de la cita
                campos = _extraer_campos_cita(texto_msg)
                if not campos:
                    logger.warning(f"[IMPORT] No se extrajeron campos del mensaje #{idx}")
                    errores += 1
                    detalles.append({
                        "numero": idx,
                        "estado": "error",
                        "razon": "No se extrajeron los campos correctamente",
                    })
                    continue

                # Parsear la fecha y hora
                fecha_hora = _parsear_fecha_hora_del_mensaje(campos["cuando"])
                if not fecha_hora:
                    logger.warning(f"[IMPORT] No se pudo parsear: {campos['cuando']}")
                    errores += 1
                    detalles.append({
                        "numero": idx,
                        "nombre": campos.get("nombre", "?"),
                        "estado": "error",
                        "razon": f"No se pudo parsear fecha: {campos['cuando']}",
                    })
                    continue

                # Agendar la cita en Google Calendar
                resultado = await agendar_cita(
                    nombre=campos["nombre"],
                    telefono="",
                    dispositivo=campos["dispositivo"],
                    problema=campos["problema"],
                    fecha_hora=fecha_hora,
                    asesor=campos["asesor"],
                )

                if resultado.get("ok"):
                    importadas += 1
                    detalles.append({
                        "numero": idx,
                        "nombre": campos["nombre"],
                        "dispositivo": campos["dispositivo"],
                        "problema": campos["problema"],
                        "fecha_hora": fecha_hora.isoformat(),
                        "asesor": campos["asesor"],
                        "estado": "importada",
                        "confirmacion": resultado.get("confirmacion", ""),
                    })
                    logger.info(f"[IMPORT] ✅ Importada: {campos['nombre']}")
                else:
                    error_msg = resultado.get("error", "").lower()
                    if "ya existe" in error_msg or "duplicate" in error_msg:
                        ya_existentes += 1
                        detalles.append({
                            "numero": idx,
                            "nombre": campos["nombre"],
                            "estado": "ya_existente",
                            "razon": resultado.get("error", "Ya existe"),
                        })
                        logger.info(f"[IMPORT] ℹ️ Ya existe: {campos['nombre']}")
                    else:
                        errores += 1
                        detalles.append({
                            "numero": idx,
                            "nombre": campos["nombre"],
                            "estado": "error",
                            "razon": resultado.get("error", "Error desconocido"),
                        })
                        logger.warning(f"[IMPORT] ❌ Error: {resultado.get('error')}")

            except Exception as e:
                errores += 1
                logger.error(f"[IMPORT] Excepción en mensaje #{idx}: {e}")
                detalles.append({
                    "numero": idx,
                    "estado": "error",
                    "razon": str(e),
                })

        logger.info(
            f"[IMPORT] ✅ Resumen: {importadas} importadas, {ya_existentes} existentes, {errores} errores"
        )

        return {
            "ok": True,
            "total_encontradas": total_encontradas,
            "importadas": importadas,
            "ya_existentes": ya_existentes,
            "errores": errores,
            "timestamp": datetime.now(ZONA_CDMX).isoformat(),
            "detalles": detalles,
        }

    except Exception as e:
        logger.error(f"[API] Error en POST /api/calendar/importar-de-texto: {e}")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": str(e)}
        )


@app.post("/api/calendar/importar-historico")
async def importar_citas_historicas():
    """
    Importa citas del grupo WhatsApp a Google Calendar.
    Lee mensajes del grupo "Taller Interno TS" desde Whapi.cloud.

    POST /api/calendar/importar-historico

    Retorna:
    {
        "ok": bool,
        "total_encontradas": int,
        "importadas": int,
        "ya_existentes": int,
        "errores": int,
        "detalles": [...]
    }
    """
    try:
        ahora = datetime.now(ZONA_CDMX)
        hace_12_dias = ahora - timedelta(days=12)

        logger.info(f"[IMPORT] Buscando citas desde {hace_12_dias.date()} hasta {ahora.date()}")

        # 1. Obtener el ID del grupo
        grupo_id = await _obtener_grupo_id_whapi()
        if not grupo_id:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "No se encontró el grupo 'Taller Interno TS'"}
            )

        # 2. Obtener mensajes del grupo desde Whapi
        mensajes_whapi = await _obtener_mensajes_grupo_whapi(grupo_id, limite=200)

        # 3. Filtrar solo los que contienen "NUEVA CITA AGENDADA" y son de los últimos 12 días
        mensajes_validos = []
        for msg in mensajes_whapi:
            # Whapi retorna timestamp en segundos o milisegundos
            timestamp_ms = msg.get("timestamp", 0)
            if timestamp_ms > 1e10:  # milisegundos
                msg_time = datetime.fromtimestamp(timestamp_ms / 1000, tz=ZONA_CDMX)
            else:  # segundos
                msg_time = datetime.fromtimestamp(timestamp_ms, tz=ZONA_CDMX)

            # Filtrar por fecha
            if msg_time < hace_12_dias:
                continue

            # Filtrar por contenido
            texto = msg.get("text", {}).get("body", "").strip()
            if "NUEVA CITA AGENDADA" not in texto:
                continue

            mensajes_validos.append({
                "timestamp": msg_time,
                "content": texto,
                "message_id": msg.get("id", ""),
            })

        logger.info(f"[IMPORT] Encontrados {len(mensajes_validos)} mensajes con citas")

        total_encontradas = len(mensajes_validos)
        importadas = 0
        ya_existentes = 0
        errores = 0
        detalles = []

        # 4. Procesar cada mensaje
        for msg in mensajes_validos:
            try:
                # Extraer campos de la cita
                campos = _extraer_campos_cita(msg["content"])
                if not campos:
                    logger.warning(f"[IMPORT] No se extrajeron campos de cita del mensaje ID {msg['message_id']}")
                    errores += 1
                    detalles.append({
                        "timestamp": msg["timestamp"].isoformat(),
                        "estado": "error",
                        "razon": "No se extrajeron los campos correctamente",
                    })
                    continue

                # Parsear la fecha y hora
                fecha_hora = _parsear_fecha_hora_del_mensaje(campos["cuando"])
                if not fecha_hora:
                    logger.warning(f"[IMPORT] No se pudo parsear fecha/hora: {campos['cuando']}")
                    errores += 1
                    detalles.append({
                        "timestamp": msg["timestamp"].isoformat(),
                        "nombre": campos.get("nombre", "?"),
                        "estado": "error",
                        "razon": f"No se pudo parsear fecha: {campos['cuando']}",
                    })
                    continue

                # Agendar la cita en Google Calendar
                resultado = await agendar_cita(
                    nombre=campos["nombre"],
                    telefono="",  # No tenemos el teléfono del grupo
                    dispositivo=campos["dispositivo"],
                    problema=campos["problema"],
                    fecha_hora=fecha_hora,
                    asesor=campos["asesor"],
                )

                if resultado.get("ok"):
                    importadas += 1
                    detalles.append({
                        "timestamp": msg["timestamp"].isoformat(),
                        "nombre": campos["nombre"],
                        "dispositivo": campos["dispositivo"],
                        "problema": campos["problema"],
                        "fecha_hora": fecha_hora.isoformat(),
                        "asesor": campos["asesor"],
                        "estado": "importada",
                        "confirmacion": resultado.get("confirmacion", ""),
                    })
                    logger.info(f"[IMPORT] ✅ Importada cita: {campos['nombre']} - {fecha_hora}")
                else:
                    # Revisar si es porque ya existe
                    error_msg = resultado.get("error", "").lower()
                    if "ya existe" in error_msg or "duplicate" in error_msg:
                        ya_existentes += 1
                        detalles.append({
                            "timestamp": msg["timestamp"].isoformat(),
                            "nombre": campos["nombre"],
                            "estado": "ya_existente",
                            "razon": resultado.get("error", "Ya existe en calendario"),
                        })
                        logger.info(f"[IMPORT] ℹ️ Ya existe: {campos['nombre']}")
                    else:
                        errores += 1
                        detalles.append({
                            "timestamp": msg["timestamp"].isoformat(),
                            "nombre": campos["nombre"],
                            "estado": "error",
                            "razon": resultado.get("error", "Error desconocido"),
                        })
                        logger.warning(f"[IMPORT] ❌ Error agendando {campos['nombre']}: {resultado.get('error')}")

            except Exception as e:
                errores += 1
                logger.error(f"[IMPORT] Excepción procesando cita: {e}")
                detalles.append({
                    "timestamp": msg["timestamp"].isoformat(),
                    "estado": "error",
                    "razon": str(e),
                })

        logger.info(
            f"[IMPORT] ✅ Resumen: {importadas} importadas, {ya_existentes} ya existentes, {errores} errores"
        )

        return {
            "ok": True,
            "total_encontradas": total_encontradas,
            "importadas": importadas,
            "ya_existentes": ya_existentes,
            "errores": errores,
            "timestamp": ahora.isoformat(),
            "detalles": detalles,
        }

    except Exception as e:
        logger.error(f"[API] Error en POST /api/calendar/importar-historico: {e}")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": str(e)}
        )


# ==================================================================================
# SCHEDULER PARA CITAS - ENVÍO DIARIO A LAS 9:00 AM
# ==================================================================================

async def scheduler_citas_diarias():
    """
    Scheduler que envía reporte de citas a las 9:00 AM México (CDMX).
    Se ejecuta cada 30 segundos para revisar si es hora de enviar.
    """
    tz_mexico = pytz.timezone('America/Mexico_City')

    while True:
        try:
            ahora = datetime.now(tz_mexico)

            # Si es 9:00 AM (entre 9:00:00 y 9:00:59)
            if ahora.hour == 9 and ahora.minute == 0:
                logger.info("[SCHEDULER-CITAS] ⏰ Es las 9:00 AM - Enviando reporte de citas...")

                try:
                    reporte = await obtener_citas_hoy_formateadas()

                    # Aquí iría el código para enviar a WhatsApp
                    # Uso el proveedor existente: proveedor.enviar_mensaje()
                    try:
                        destino = GRUPO_INTERNO if GRUPO_INTERNO else _NUMERO_NEGOCIO
                        await proveedor.enviar_mensaje(destino, reporte)
                        logger.info("[SCHEDULER-CITAS] ✅ Reporte de citas enviado al grupo")
                    except Exception as e:
                        logger.warning(f"[SCHEDULER-CITAS] No se pudo enviar a WhatsApp: {e}")

                    # Esperar 2 minutos para no dispararse múltiples veces
                    await asyncio.sleep(120)

                except Exception as e:
                    logger.error(f"[SCHEDULER-CITAS] Error obteniendo reporte: {e}")

        except Exception as e:
            logger.error(f"[SCHEDULER-CITAS] Error general en scheduler: {e}")

        # Revisar cada 30 segundos
        await asyncio.sleep(30)



