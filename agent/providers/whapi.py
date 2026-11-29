# agent/providers/whapi.py — Adaptador para Whapi.cloud
# Generado por AgentKit

import os
import json
import logging
import httpx
from dataclasses import dataclass
from fastapi import Request
import asyncio
from agent.providers.base import ProveedorWhatsApp, MensajeEntrante, partir_mensaje, negrita_whatsapp, PAUSA_ENTRE_MENSAJES

logger = logging.getLogger("agentkit")

# Cache de nombres de grupos (chat_id → nombre)
_cache_grupos: dict[str, str] = {}


# ── Registro de mensajes que envía el BOT ─────────────────────────────────────
# Whapi manda un webhook (from_me=True) por CADA mensaje saliente, también los que envía
# el propio bot por la API. main.py los guardaba como "[DUEÑO] ..." (intervención manual),
# lo que duplicaba el historial y apagaba el motor de precios (que se desactiva cuando el
# último mensaje es del dueño). Aquí se registra lo que envía el bot para reconocer su eco.
import hashlib as _hashlib
import time as _time

_ECO_TTL = 15 * 60
_enviados_ids: dict[str, float] = {}
_enviados_txt: dict[str, float] = {}


def _clave_txt(destino: str, texto: str) -> str:
    num = "".join(ch for ch in (destino or "") if ch.isdigit())
    return num + ":" + _hashlib.sha1((texto or "").strip().encode("utf-8", "replace")).hexdigest()


def _limpiar_registro() -> None:
    ahora = _time.time()
    for d in (_enviados_ids, _enviados_txt):
        for k in [k for k, t in d.items() if ahora - t > _ECO_TTL]:
            d.pop(k, None)


def registrar_envio_bot(destino: str, texto: str = "", mensaje_id: str = "") -> None:
    _limpiar_registro()
    if mensaje_id:
        _enviados_ids[mensaje_id] = _time.time()
    if texto:
        _enviados_txt[_clave_txt(destino, texto)] = _time.time()


def es_eco_del_bot(mensaje_id: str, telefono: str, texto: str, source: str = "") -> bool:
    """True si un mensaje from_me lo envió el bot (y no el dueño desde su teléfono)."""
    if (source or "").lower() == "api":
        return True
    if mensaje_id and mensaje_id in _enviados_ids:
        return True
    return bool(texto) and _clave_txt(telefono, texto) in _enviados_txt


@dataclass
class MensajeEntranteWhapi(MensajeEntrante):
    fuente: str = "desconocido"
    fuente_detalle: str = ""


class ProveedorWhapi(ProveedorWhatsApp):

    def __init__(self):
        self.token = os.getenv("WHAPI_TOKEN")
        self.url_envio = "https://gate.whapi.cloud/messages/text"

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.token}",
            # charset=utf-8 explícito: evita que Whapi interprete el body como Latin-1
            # (causa de mojibake en emojis: ✅ → âœ…, 📋 → ðŸ"‹, etc.)
            "Content-Type": "application/json; charset=utf-8",
        }

    async def _obtener_nombre_grupo(self, chat_id: str) -> str:
        """Consulta el nombre del grupo vía API con cache."""
        if chat_id in _cache_grupos:
            return _cache_grupos[chat_id]
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                r = await client.get(
                    f"https://gate.whapi.cloud/groups/{chat_id}",
                    headers={"Authorization": f"Bearer {self.token}"},
                )
                if r.status_code == 200:
                    nombre = r.json().get("name", "") or r.json().get("subject", "")
                    if nombre:
                        _cache_grupos[chat_id] = nombre
                    return nombre
        except Exception:
            pass
        return ""

    def _detectar_fuente(self, msg: dict) -> tuple[str, str]:
        referral = msg.get("referral") or msg.get("ad") or {}
        if not referral:
            return "organico", ""
        source_type = referral.get("source_type", "").lower()
        source_url  = referral.get("source_url", "")
        headline    = referral.get("headline", "")
        ctwa_clid   = referral.get("ctwa_clid", "")
        if source_type == "ad" or ctwa_clid:
            fuente = "instagram_ad" if "instagram" in source_url.lower() else "facebook_ad"
            return fuente, (headline or source_url or ctwa_clid)[:200]
        return "organico", ""

    async def parsear_webhook(self, request: Request) -> list[MensajeEntrante]:
        try:
            body = await request.json()
        except Exception as e:
            logger.error(f"[WHAPI] Error parseando JSON del webhook: {e}")
            return []

        if not body or not isinstance(body, dict):
            logger.warning("[WHAPI] Payload vacío o no es diccionario")
            return []

        mensajes = []

        for msg in body.get("messages", []):
            chat_id  = msg.get("chat_id", "")
            if str(chat_id).endswith(("@broadcast", "@newsletter")):
                continue   # estados y canales de WhatsApp: nunca son clientes
            from_raw = msg.get("from", chat_id)  # sender en grupos
            es_grupo = chat_id.endswith("@g.us")

            # Limpiar teléfonos
            def _limpiar(s: str) -> str:
                return s.replace("@s.whatsapp.net", "").replace("@c.us", "").replace("@g.us", "")

            if es_grupo:
                remitente = _limpiar(from_raw)
                telefono  = _limpiar(chat_id)   # group_id sin sufijo (para identificación)
                chat_id_raw = chat_id            # con @g.us (para responder al grupo)
                # Intentar nombre del grupo desde el payload primero
                nombre_grupo = (
                    msg.get("chat", {}).get("name", "")
                    or msg.get("chat", {}).get("subject", "")
                )
                if not nombre_grupo:
                    nombre_grupo = await self._obtener_nombre_grupo(chat_id)
            else:
                remitente    = ""
                telefono     = _limpiar(chat_id)
                chat_id_raw  = chat_id
                nombre_grupo = ""

            tipo  = msg.get("type", "text")
            texto = msg.get("text", {}).get("body", "") if tipo == "text" else ""
            fuente, detalle = self._detectar_fuente(msg)

            # Extraer URL de media para imágenes y thumbnail para videos
            media_url = ""
            media_thumbnail_b64 = ""
            media_id = ""
            media_mime_type = ""

            if tipo == "image":
                img_data = msg.get("image") or msg.get("media") or {}
                logger.info(f"[WHAPI IMAGE] payload keys: {list(img_data.keys())} | raw: {str(img_data)[:200]}")
                media_url = (
                    img_data.get("url") or img_data.get("link") or
                    img_data.get("download_url") or img_data.get("file_url") or ""
                )
                media_id = img_data.get("id") or img_data.get("media_id") or ""
                media_mime_type = img_data.get("mimetype") or img_data.get("mime_type") or "image/jpeg"
                logger.info(f"[WHAPI IMAGE] media_url='{media_url[:80]}' media_id='{media_id}'")

            elif tipo == "video":
                vid_data = msg.get("video") or msg.get("media") or {}
                media_thumbnail_b64 = vid_data.get("jpegThumbnail") or vid_data.get("jpeg_thumbnail") or ""
                media_url = vid_data.get("url") or vid_data.get("link") or ""
                media_id = vid_data.get("id") or vid_data.get("media_id") or ""
                media_mime_type = vid_data.get("mimetype") or "video/mp4"

            mensajes.append(MensajeEntranteWhapi(
                telefono     = telefono or _limpiar(chat_id),
                texto        = texto,
                mensaje_id   = msg.get("id", ""),
                es_propio    = bool(msg.get("from_me") or msg.get("is_from_me")),
                tipo         = tipo,
                es_grupo     = es_grupo,
                remitente    = remitente,
                nombre_grupo = nombre_grupo,
                chat_id_raw  = chat_id_raw,
                fuente       = fuente,
                fuente_detalle = detalle,
                media_url    = media_url,
                media_thumbnail_b64 = media_thumbnail_b64,
                media_id     = media_id,
                media_mime_type = media_mime_type,
            ))
            mensajes[-1].source = str(msg.get("source", "") or "")

        return mensajes

    async def enviar_typing(self, telefono: str) -> None:
        if not self.token:
            return
        chat_id = telefono if "@" in telefono else f"{telefono}@s.whatsapp.net"
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(
                    f"https://gate.whapi.cloud/chats/{chat_id}/typing",
                    headers={"Authorization": f"Bearer {self.token}"},
                )
        except Exception:
            pass

    async def enviar_mensaje(self, destino: str, mensaje: str) -> bool:
        """Envía a un número o a un grupo (group_id con @g.us)."""
        mensaje = negrita_whatsapp(mensaje)
        partes = partir_mensaje(mensaje)
        if len(partes) > 1:
            ok = True
            for i, parte in enumerate(partes):
                if i:
                    await asyncio.sleep(PAUSA_ENTRE_MENSAJES)
                ok = await self.enviar_mensaje(destino, parte) and ok
            return ok
        if not self.token:
            logger.warning("WHAPI_TOKEN no configurado")
            return False
        if str(destino).endswith(("@broadcast", "@newsletter")) or "broadcast" in str(destino):
            logger.error(f"[WHAPI] BLOQUEADO envío a {destino} (estado/canal)")
            return False

        # ⚠️ CRÍTICO: Asegurar que el mensaje es UTF-8 válido
        # Evitar mojibake (corrupción de caracteres especiales como ¡ → Â¡)
        try:
            # Verificar que el mensaje es UTF-8 válido
            if isinstance(mensaje, str):
                # Codificar a UTF-8 explícitamente y decodificar para validar
                mensaje_limpio = mensaje.encode('utf-8', errors='replace').decode('utf-8')
                logger.debug(f"[WHAPI ENCODING] Mensaje validado como UTF-8: {mensaje_limpio[:80]}")
            else:
                mensaje_limpio = str(mensaje)
        except Exception as e:
            logger.error(f"[WHAPI ENCODING] Error validando UTF-8: {e}")
            mensaje_limpio = mensaje

        # Fuera de horario: a clientes no se les promete atención humana "en breve" (horario.py)
        if not str(destino).endswith("@g.us"):
            try:
                from agent.horario import ajustar_promesas
                mensaje_limpio = ajustar_promesas(mensaje_limpio)
            except Exception as e:
                logger.error(f"[HORARIO] No se pudo ajustar el mensaje: {e}")

        async with httpx.AsyncClient() as client:
            payload = {
                "to": destino,
                "body": mensaje_limpio,
            }
            # ⚠️ Forzar serialización JSON ASCII-safe: cada emoji se convierte
            # a \uXXXX escapes. Esto elimina cualquier ambigüedad de encoding
            # entre nuestro servidor y la API de Whapi (causa probada de mojibake).
            body_bytes = json.dumps(payload, ensure_ascii=True).encode("ascii")

            registrar_envio_bot(destino, mensaje_limpio)   # antes de enviar: el eco puede llegar muy rápido
            r = await client.post(
                self.url_envio,
                content=body_bytes,
                headers=self._headers(),
            )
            if r.status_code != 200:
                logger.error(f"Error Whapi: {r.status_code} — {r.text}")
                logger.error(f"[WHAPI] Mensaje fallido: {mensaje_limpio[:100]}")
            else:
                logger.info(f"[WHAPI] ✅ Mensaje enviado a {destino}")
                try:
                    registrar_envio_bot(destino, mensaje_id=str((r.json().get("message") or {}).get("id", "")))
                except Exception:
                    pass
            return r.status_code == 200

    async def enviar_imagen_bytes(
        self,
        destino: str,
        imagen_bytes: bytes,
        mime_type: str = "image/jpeg",
        caption: str = "",
    ) -> bool:
        """Envía una imagen (bytes) con caption opcional vía Whapi /messages/image."""
        if not self.token:
            logger.warning("[WHAPI] Token no configurado — imagen no enviada")
            return False
        import base64
        b64 = base64.standard_b64encode(imagen_bytes).decode("ascii")
        payload = {
            "to": destino,
            "media": f"data:{mime_type};base64,{b64}",
        }
        if caption:
            payload["caption"] = caption
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.post(
                    "https://gate.whapi.cloud/messages/image",
                    json=payload,
                    headers=self._headers(),
                )
                if r.status_code not in (200, 201):
                    logger.error(f"[WHAPI] Error enviando imagen: {r.status_code} — {r.text[:120]}")
                    return False
                logger.info(f"[WHAPI] ✅ Imagen enviada a {destino}")
                return True
        except Exception as e:
            logger.error(f"[WHAPI] Excepción enviando imagen: {e}")
            return False

    async def enviar_documento_bytes(
        self,
        destino: str,
        documento_bytes: bytes,
        filename: str = "documento.pdf",
        caption: str = "",
        mime_type: str = "application/pdf",
    ) -> bool:
        """Envía un documento (ej. PDF) vía Whapi /messages/document (media = data URI base64)."""
        if not self.token:
            logger.warning("[WHAPI] Token no configurado — documento no enviado")
            return False
        import base64
        b64 = base64.standard_b64encode(documento_bytes).decode("ascii")
        payload = {
            "to": destino,
            "media": f"data:{mime_type};name={filename};base64,{b64}",
            "filename": filename,
            "caption": caption,
        }
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                r = await client.post(
                    "https://gate.whapi.cloud/messages/document",
                    json=payload,
                    headers=self._headers(),
                )
                if r.status_code not in (200, 201):
                    logger.error(f"[WHAPI] Error enviando documento: {r.status_code} — {r.text[:160]}")
                    return False
                logger.info(f"[WHAPI] ✅ Documento {filename} enviado a {destino}")
                return True
        except Exception as e:
            logger.error(f"[WHAPI] Excepción enviando documento: {e}")
            return False
