# Al agendar una cita nueva se borran las citas futuras anteriores del mismo teléfono.
import asyncio
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ZONA = ZoneInfo("America/Mexico_City")


def _ev(id_, tel, dt):
    return {"id": id_, "telefono": tel, "nombre": "Ana", "inicio": dt.isoformat()}


def test_reagendar_borra_cita_vieja(monkeypatch):
    from agent import reagendado as r, google_calendar as gc, appointment_notifications as an
    from agent.memory import inicializar_db, async_session
    from sqlalchemy import text

    tel = f"52155{random.randint(10**7, 10**8 - 1)}"
    base = (datetime.now(ZONA) + timedelta(days=3)).replace(hour=12, minute=0, second=0, microsecond=0)
    sabado, domingo = base, base + timedelta(days=1)

    async def falso_rango(d, h):
        return [_ev("viejo", tel, sabado), _ev("nuevo", tel, domingo),
                _ev("otro_cliente", "5215500000000", sabado)]

    borrados, avisos = [], []

    async def falso_cancel(eid):
        borrados.append(eid)
        return True

    async def falso_grupo(msg, reintentos=2, mentions=None):
        avisos.append(msg)
        return True

    monkeypatch.setattr(gc, "obtener_eventos_rango", falso_rango)
    monkeypatch.setattr(gc, "cancelar_cita", falso_cancel)
    monkeypatch.setattr(an, "_enviar_grupo", falso_grupo)

    async def correr():
        await inicializar_db()
        async with async_session() as s:
            for fh in (sabado, domingo):
                await s.execute(text(
                    "INSERT INTO citas (nombre, telefono, dispositivo, problema, fecha_hora) "
                    "VALUES ('Ana', :t, 'PS5', 'x', :f)"), {"t": tel, "f": fh.replace(tzinfo=None)})
            await s.commit()
        anuladas = await r.reagendar_limpiando(tel, "Ana", domingo, "nuevo")
        async with async_session() as s:
            n = (await s.execute(text("SELECT COUNT(*) FROM citas WHERE telefono=:t"), {"t": tel})).scalar()
            await s.execute(text("DELETE FROM citas WHERE telefono=:t"), {"t": tel})
            await s.commit()
        return anuladas, n

    anuladas, n = asyncio.run(correr())
    assert borrados == ["viejo"]          # solo el viejo del mismo cliente
    assert len(anuladas) == 1
    assert n == 1                          # queda solo la fila nueva en BD
    assert len(avisos) == 1 and "REAGENDADA" in avisos[0]


def test_misma_cita_ajuste_de_minutos_no_se_borra(monkeypatch):
    from agent import reagendado as r, google_calendar as gc
    tel = "5215512345678"
    base = (datetime.now(ZONA) + timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)

    async def falso_rango(d, h):
        return [_ev("mismo", tel, base + timedelta(minutes=30))]

    monkeypatch.setattr(gc, "obtener_eventos_rango", falso_rango)
    viejos = asyncio.run(r._eventos_viejos_calendar(tel, base, "nuevo"))
    assert viejos == []
