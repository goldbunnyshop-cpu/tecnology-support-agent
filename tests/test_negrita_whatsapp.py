# 29 nov 2026: **negrita** de Markdown → *negrita* de WhatsApp.
from agent.providers.base import negrita_whatsapp as n


def test_convierte_doble_asterisco():
    assert n("cuesta **$2,900 MXN** (incluye pantalla)") == "cuesta *$2,900 MXN* (incluye pantalla)"
    assert n("**uno** y **dos**") == "*uno* y *dos*"


def test_no_toca_lo_demas():
    assert n("ya va en *negrita* de WhatsApp") == "ya va en *negrita* de WhatsApp"
    assert n("sin formato") == "sin formato"
    assert n("5 ** 2 y ** suelto") == "5 ** 2 y ** suelto"
    assert n(None) is None
