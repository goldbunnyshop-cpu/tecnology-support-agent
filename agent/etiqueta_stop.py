# agent/etiqueta_stop.py — La lista/etiqueta "📌" de WhatsApp Business detiene al bot en ese chat
#
# Christian marca un chat con 📌 en WhatsApp Business → el bot queda DETENIDO en ese cliente
# (mismo efecto que `stop: NÚMERO` en el grupo). Al quitar 📌, el bot retoma, pero SOLO si el
# stop lo puso la etiqueta (un `stop:` manual o un opt-out del cliente nunca se reactivan solos).
#
# Mecanismo:
#   1) Webhook `chats.patch` de Whapi (aviso inmediato cuando cambian las etiquetas de un chat).
#   2) Reconciliación cada 5 min: lee los chats con 📌 por API y detiene los que falten
#      (cubre webhooks perdidos, p. ej. durante un redeploy). Solo AGREGA stops, nunca reactiva:
#      Whapi no ve chats anteriores a la vinculación y podría confundir "no visible" con "sin etiqueta".
#
# Variables opcionales:
#   ETIQUETA_STOP        texto que debe contener el nombre de la etiqueta (default "📌")
#   ETIQUETA_STOP_ID     id de la etiqueta en Whapi (más robusto que el nombre; opcional)
#   ETIQUETA_STOP_ACTIVA "0" apaga todo el mecanismo

import os
import re
import asyncio
import logging
import unicodedata

import httpx

logger = logging.getLogger("agentkit")

RAZON_STOP = "etiqueta_pin"
DETENIDO_POR = "etiqueta"
_INTERVALO_RECONCILIAR_SEG = 300


def activa() -> bool:
    return os.getenv("ETIQUETA_STOP_ACTIVA", "1").strip() != "0"


def _limpiar(t: str) -> str:
    """Quita selectores de variación, ZWJ y espacios: '📌' y '📌\\ufe0f' comparan igual."""
    t = unicodedata.normalize("NFC", str(t or ""))
    return re.sub(r"[\ufe0e\ufe0f\u200d\s]+", "", t).lower()


def es_etiqueta_stop(label: dict) -> bool:
    if not isinstance(label, dict):
        return False
    id_cfg = os.getenv("ETIQUETA_STOP_ID", "").strip()
    if id_cfg and str(label.get("id", "")).strip() == id_cfg:
        return True
    objetivo = _limpiar(os.getenv("ETIQUETA_STOP", "📌"))
    return bool(objetivo) and objetivo in _limpiar(label.get("name", ""))


def _tiene_pin(labels) -> bool:
    return any(es_etiqueta_stop(l) for l in (labels or []) if isinstance(l, dict))


def _telefono_de_chat(chat_id: str) -> str:
    """Solo chats individuales con número real. Grupos, @lid, etc. → ''."""
    chat_id = str(chat_id or "")
    if not chat_id.endswith(("@s.whatsapp.net", "@c.us")):
        return ""
    return re.sub(r"\D", "", chat_id.split("@")[0])


def extraer_cambios(body: dict) -> list[dict]:
    """
    Del payload `chats.patch` de Whapi devuelve:
      [{"telefono": str, "tiene_pin": bool, "tenia_pin": bool, "labels_cambiaron": bool}]
    Tolerante a variantes: las etiquetas pueden venir en el item o dentro de after_update/before_update.
    """
    if not isinstance(body, dict):
        return []
    evento = body.get("event") or {}
    if not (isinstance(evento, dict) and evento.get("type") == "chats"):
        return []

    salida = []
    for item in body.get("chats_updates") or []:
        if not isinstance(item, dict):
            continue
        despues = item.get("after_update") or {}
        antes = item.get("before_update") or {}
        chat_id = despues.get("id") or antes.get("id") or item.get("id") or ""
        telefono = _telefono_de_chat(chat_id)
        if not telefono:
            continue
        cambios = item.get("changes") or []
        labels_cambiaron = "labels" in cambios
        labels_ahora = item.get("labels")
        if labels_ahora is None:
            labels_ahora = despues.get("labels")
        if labels_ahora is None and not labels_cambiaron:
            continue  # cambio de mute/último mensaje: no nos interesa
        salida.append({
            "telefono": telefono,
            "tiene_pin": _tiene_pin(labels_ahora),
            "tenia_pin": _tiene_pin(antes.get("labels")),
            "labels_cambiaron": labels_cambiaron or labels_ahora is not None,
        })
    return salida


async def procesar_chats_patch(body: dict, es_interno, avisar=None) -> int:
    """Aplica stop/reactivación según las etiquetas. Retorna cuántos chats cambió."""
    if not activa():
        return 0
    from agent.memory import detener_numero, reactivar_numero_si_razon

    cambiados = 0
    for c in extraer_cambios(body):
        tel = c["telefono"]
        if es_interno(tel):
            continue
        try:
            if c["tiene_pin"]:
                ok, _ = await detener_numero(tel, razon=RAZON_STOP, detenido_por=DETENIDO_POR)
                if ok:
                    cambiados += 1
                    logger.warning(f"[PIN] {tel} marcado con 📌 — bot DETENIDO")
                    if avisar:
                        await avisar(f"📌 Bot detenido en {tel} (etiqueta 📌). Para retomar, quita 📌 del chat o escribe on: {tel}")
            elif c["tenia_pin"] and c["labels_cambiaron"]:
                ok, _ = await reactivar_numero_si_razon(tel, RAZON_STOP, reactivado_por=DETENIDO_POR)
                if ok:
                    cambiados += 1
                    logger.info(f"[PIN] {tel} sin 📌 — bot REACTIVADO")
                    if avisar:
                        await avisar(f"▶️ Bot reactivado en {tel} (se quitó 📌).")
        except Exception as e:
            logger.error(f"[PIN] Error aplicando etiqueta a {tel}: {e}")
    return cambiados


async def _telefonos_con_pin() -> set[str]:
    """Teléfonos (solo dígitos) de los chats con 📌 según la API de Whapi. Lanza si la API falla."""
    from agent.etiquetas import _ids_de_chats
    h = {"Authorization": f"Bearer {os.getenv('WHAPI_TOKEN', '')}"}
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get("https://gate.whapi.cloud/labels", headers=h)
        r.raise_for_status()
        data = r.json()
        lista = data.get("labels", data) if isinstance(data, dict) else data
        ids = [str(l.get("id")) for l in lista if es_etiqueta_stop(l)]
        tels: set[str] = set()
        for lid in ids:
            r = await c.get(f"https://gate.whapi.cloud/labels/{lid}", headers=h, params={"count": 500})
            r.raise_for_status()
            for x in _ids_de_chats(r.json()):
                t = _telefono_de_chat(x)
                if t:
                    tels.add(t)
        return tels


async def reconciliar(es_interno) -> int:
    """Detiene los chats con 📌 que aún no estén detenidos. Nunca reactiva. Retorna cuántos detuvo."""
    if not activa() or os.getenv("WHATSAPP_PROVIDER", "whapi").lower() != "whapi":
        return 0
    from agent.memory import detener_numero
    try:
        tels = await _telefonos_con_pin()
    except Exception as e:
        logger.error(f"[PIN] Reconciliación omitida (API falló): {e}")
        return 0
    n = 0
    for t in tels:
        if es_interno(t):
            continue
        ok, _ = await detener_numero(t, razon=RAZON_STOP, detenido_por=DETENIDO_POR)
        if ok:
            n += 1
            logger.warning(f"[PIN] Reconciliación: {t} tenía 📌 y no estaba detenido — DETENIDO")
    return n


async def loop_reconciliar(es_interno) -> None:
    await asyncio.sleep(60)
    while True:
        try:
            await reconciliar(es_interno)
        except Exception as e:
            logger.error(f"[PIN] Error en loop de reconciliación: {e}")
        await asyncio.sleep(_INTERVALO_RECONCILIAR_SEG)
