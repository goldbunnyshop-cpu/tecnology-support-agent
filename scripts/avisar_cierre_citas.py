# scripts/avisar_cierre_citas.py — Avisa a clientes con cita en días sin laborar
#
# Busca en Google Calendar las citas de los días de agent/horario.py::DIAS_CERRADOS
# y escribe a cada cliente para que reagende.
#
# Uso (desde la raíz del repo, con las variables de entorno de Railway):
#   python scripts/avisar_cierre_citas.py            # SOLO muestra a quién avisaría (no envía)
#   python scripts/avisar_cierre_citas.py --enviar   # envía los avisos por WhatsApp

import asyncio
import os
import re
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv()

from agent.google_calendar import obtener_eventos_rango
from agent.horario import DIAS_CERRADOS, mensaje_dia_cerrado
from agent.providers import obtener_proveedor


def _normalizar(tel: str) -> str:
    """Deja solo dígitos (formato que usa el proveedor, sin @s.whatsapp.net)."""
    return re.sub(r"\D", "", tel or "")


async def main(enviar: bool):
    hoy = date.today()
    fechas = sorted(f for f in DIAS_CERRADOS if f >= hoy)
    if not fechas:
        print("No hay días cerrados próximos.")
        return
    eventos = await obtener_eventos_rango(fechas[0], fechas[-1])
    proveedor = obtener_proveedor() if enviar else None
    avisados = set()
    for ev in eventos:
        ini = ev.get("inicio")
        if not ini:
            continue
        f = ini.date() if hasattr(ini, "date") else date.fromisoformat(str(ini)[:10])
        if f not in DIAS_CERRADOS:
            continue
        tel = _normalizar(ev.get("telefono", ""))
        if not tel:
            print(f"⚠️ SIN TELÉFONO — {f} {ev.get('hora')} {ev.get('nombre')} (avisar a mano)")
            continue
        if (tel, f) in avisados:
            continue
        avisados.add((tel, f))
        msg = (
            f"Hola {ev.get('nombre', '')} 👋 te escribimos de Tecnology Support. "
            f"Tu cita del {ev.get('fecha_txt', f)} a las {ev.get('hora')} cae en un día en que el módulo "
            f"estará cerrado por descanso de fin de año 🎄.\n\n"
            f"{mensaje_dia_cerrado(f).split('. ', 1)[1]}"
        )
        print(f"{'ENVIANDO' if enviar else 'AVISARÍA'} → {tel} | {f} {ev.get('hora')} | {ev.get('nombre')}")
        if enviar:
            ok = await proveedor.enviar_mensaje(tel, msg)
            print("   ", "✅ enviado" if ok else "❌ falló")
    print(f"\nTotal: {len(avisados)} cliente(s)." + ("" if enviar else " (simulación; usa --enviar para mandar)"))


if __name__ == "__main__":
    asyncio.run(main("--enviar" in sys.argv))
