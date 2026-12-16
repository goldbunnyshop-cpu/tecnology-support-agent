# Etiqueta 📌 de WhatsApp Business → detiene al bot en ese chat (como stop:) y lo reactiva al quitarla.
import asyncio

from agent import etiqueta_stop as E


def _patch(chat_id, labels_antes, labels_despues, cambios=("labels",)):
    return {
        "chats_updates": [{
            "before_update": {"id": chat_id, "labels": labels_antes},
            "after_update": {"id": chat_id, "labels": labels_despues},
            "changes": list(cambios),
        }],
        "event": {"type": "chats", "event": "patch"},
    }


PIN = {"id": "9", "name": "📌", "color": "purple"}
OTRA = {"id": "3", "name": "Devolución"}


def test_emoji_con_o_sin_selector_de_variacion(monkeypatch):
    monkeypatch.delenv("ETIQUETA_STOP", raising=False)
    monkeypatch.delenv("ETIQUETA_STOP_ID", raising=False)
    assert E.es_etiqueta_stop({"id": "1", "name": "📌"})
    assert E.es_etiqueta_stop({"id": "1", "name": "📌\ufe0f"})
    assert E.es_etiqueta_stop({"id": "1", "name": " 📌 "})
    assert not E.es_etiqueta_stop(OTRA)


def test_por_id_configurado(monkeypatch):
    monkeypatch.setenv("ETIQUETA_STOP_ID", "42")
    assert E.es_etiqueta_stop({"id": "42", "name": "lo que sea"})


def test_extrae_pin_puesto_y_quitado(monkeypatch):
    monkeypatch.delenv("ETIQUETA_STOP_ID", raising=False)
    puesto = E.extraer_cambios(_patch("5215510032479@s.whatsapp.net", [OTRA], [OTRA, PIN]))
    assert puesto == [{"telefono": "5215510032479", "tiene_pin": True, "tenia_pin": False, "labels_cambiaron": True}]
    quitado = E.extraer_cambios(_patch("5215510032479@s.whatsapp.net", [PIN], [OTRA]))
    assert quitado[0]["tiene_pin"] is False and quitado[0]["tenia_pin"] is True


def test_ignora_grupos_lid_y_cambios_que_no_son_etiquetas():
    assert E.extraer_cambios(_patch("1203634@g.us", [], [PIN])) == []
    assert E.extraer_cambios(_patch("999999999@lid", [], [PIN])) == []
    mute = {"chats_updates": [{"after_update": {"id": "5215510032479@s.whatsapp.net", "mute": True},
                               "changes": ["mute"]}], "event": {"type": "chats", "event": "patch"}}
    assert E.extraer_cambios(mute) == []
    assert E.extraer_cambios({"messages": []}) == []


def test_labels_junto_a_after_update():
    body = {"chats_updates": [{"after_update": {"id": "5215510032479@c.us"}, "labels": [PIN], "changes": ["labels"]}],
            "event": {"type": "chats", "event": "patch"}}
    assert E.extraer_cambios(body)[0]["tiene_pin"] is True


def test_pin_detiene_y_quitar_pin_reactiva(monkeypatch):
    llamadas = []

    async def _detener(tel, razon="", detenido_por=""):
        llamadas.append(("stop", tel, razon))
        return True, "ok"

    async def _reactivar(tel, razon, reactivado_por=""):
        llamadas.append(("on", tel, razon))
        return True, "ok"

    import agent.memory as M
    monkeypatch.setattr(M, "detener_numero", _detener)
    monkeypatch.setattr(M, "reactivar_numero_si_razon", _reactivar)
    monkeypatch.delenv("ETIQUETA_STOP_ACTIVA", raising=False)
    avisos = []

    async def _avisar(t):
        avisos.append(t)

    chat = "5215510032479@s.whatsapp.net"
    asyncio.run(E.procesar_chats_patch(_patch(chat, [], [PIN]), lambda t: False, _avisar))
    asyncio.run(E.procesar_chats_patch(_patch(chat, [PIN], []), lambda t: False, _avisar))
    assert llamadas == [("stop", "5215510032479", "etiqueta_pin"), ("on", "5215510032479", "etiqueta_pin")]
    assert len(avisos) == 2


def test_no_detiene_numeros_internos(monkeypatch):
    llamadas = []

    async def _detener(*a, **k):
        llamadas.append(a)
        return True, "ok"

    import agent.memory as M
    monkeypatch.setattr(M, "detener_numero", _detener)
    asyncio.run(E.procesar_chats_patch(_patch("5215510032479@s.whatsapp.net", [], [PIN]), lambda t: True))
    assert llamadas == []


def test_apagado_con_variable(monkeypatch):
    monkeypatch.setenv("ETIQUETA_STOP_ACTIVA", "0")
    assert asyncio.run(E.procesar_chats_patch(_patch("5215510032479@s.whatsapp.net", [], [PIN]), lambda t: False)) == 0


def test_reconciliar_solo_agrega_y_si_api_falla_no_hace_nada(monkeypatch):
    monkeypatch.setenv("WHATSAPP_PROVIDER", "whapi")
    detenidos = []

    async def _detener(tel, razon="", detenido_por=""):
        detenidos.append(tel)
        return True, "ok"

    import agent.memory as M
    monkeypatch.setattr(M, "detener_numero", _detener)

    async def _tels():
        return {"5215510032479", "5215639659669"}

    monkeypatch.setattr(E, "_telefonos_con_pin", _tels)
    assert asyncio.run(E.reconciliar(lambda t: t.endswith("9669"))) == 1
    assert detenidos == ["5215510032479"]

    async def _falla():
        raise RuntimeError("sin red")

    monkeypatch.setattr(E, "_telefonos_con_pin", _falla)
    assert asyncio.run(E.reconciliar(lambda t: False)) == 0
