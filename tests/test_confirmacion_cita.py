# Confirmación SÍ/CANCELAR: interpretar, confirmar, cancelar, aviso 2 y liberación.
import asyncio
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ZONA = ZoneInfo("America/Mexico_City")


class ProvFalso:
    def __init__(self):
        self.enviados = []

    async def enviar_mensaje(self, num, msg):
        self.enviados.append((num, msg))
        return True


def test_interpretar_solo_exacto():
    from agent.confirmacion_cita import interpretar
    assert interpretar("Sí") == "si"
    assert interpretar("  SI. ") == "si"
    assert interpretar("Confirmo") == "si"
    assert interpretar("CANCELAR") == "cancelar"
    assert interpretar("no puedo") == "cancelar"
    assert interpretar("sí pero mejor el domingo") is None
    assert interpretar("cuánto cuesta") is None
    assert interpretar("no") is None


def _montar(monkeypatch, horas_faltan):
    from agent import confirmacion_cita as c, google_calendar as gc
    from agent.memory import inicializar_db
    tel = f"5215{random.randint(10**8, 10**9 - 1)}"
    fh = (datetime.now(ZONA) + timedelta(hours=horas_faltan)).replace(second=0, microsecond=0)
    eid = f"ev{random.random()}"
    borrados = []

    async def falso_cancel(e):
        borrados.append(e)
        return True

    async def falso_rango(d, h):
        return [{"id": eid}]

    monkeypatch.setattr(gc, "cancelar_cita", falso_cancel)
    monkeypatch.setattr(gc, "obtener_eventos_rango", falso_rango)
    asyncio.run(inicializar_db())
    asyncio.run(c.registrar_pendiente(eid, tel, "Ana", fh.isoformat()))
    return c, tel, eid, borrados


def test_si_confirma_y_avisa_solo_christian(monkeypatch):
    c, tel, eid, borrados = _montar(monkeypatch, 24)
    p = ProvFalso()
    r = asyncio.run(c.procesar_respuesta(tel, "Sí", p))
    assert "confirmada" in r
    assert asyncio.run(c.estado_evento(eid)) == "confirmada"
    assert len(p.enviados) == 1 and "CONFIRMÓ" in p.enviados[0][1]
    assert borrados == []
    # un segundo "sí" ya no aplica (no hay pendiente)
    assert asyncio.run(c.procesar_respuesta(tel, "Sí", p)) is None


def test_cancelar_borra_evento(monkeypatch):
    c, tel, eid, borrados = _montar(monkeypatch, 24)
    p = ProvFalso()
    r = asyncio.run(c.procesar_respuesta(tel, "cancelar", p))
    assert "cancelamos" in r
    assert borrados == [eid]
    assert asyncio.run(c.estado_evento(eid)) == "cancelada"


def test_sin_pendiente_no_intercepta(monkeypatch):
    from agent import confirmacion_cita as c
    p = ProvFalso()
    assert asyncio.run(c.procesar_respuesta("5215500000001", "sí", p)) is None


def test_aviso2_y_liberacion(monkeypatch):
    from agent.memory import async_session
    from sqlalchemy import text
    c, tel, eid, borrados = _montar(monkeypatch, 2.5)   # faltan 2.5 h → toca 2º aviso
    p = ProvFalso()
    asyncio.run(c.revisar_pendientes(p))
    assert any("aún no tenemos tu confirmación" in m for _, m in p.enviados)
    assert borrados == []

    # Simula que pasaron >1 h y faltan <1.5 h
    async def avanzar():
        async with async_session() as s:
            await s.execute(text("UPDATE confirmaciones_cita SET fecha_hora=:f, aviso2_en=:a WHERE evento_id=:e"),
                            {"f": datetime.now(ZONA).replace(tzinfo=None) + timedelta(hours=1.2),
                             "a": datetime.now(ZONA).replace(tzinfo=None) - timedelta(hours=1.5), "e": eid})
            await s.commit()
    asyncio.run(avanzar())
    p2 = ProvFalso()
    asyncio.run(c.revisar_pendientes(p2))
    assert borrados == [eid]
    assert asyncio.run(c.estado_evento(eid)) == "liberada"
    assert any("liberamos" in m for _, m in p2.enviados)
    assert any("LIBERADA" in m for _, m in p2.enviados)
