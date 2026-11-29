# 29 nov 2026: "Cambio de displey" / "El vidrio se rompió" → Claude inventó $2,900 para iPhone 12 Pro.
import asyncio

from agent.brain import (_intentar_respuesta_pricing_contextual as cotizar,
                         _guardia_precio_iphone as guardia, _normalizar_typos_display as norm)

H = [{"role": "user", "content": "Hola buenos días iPhone 12 pro"},
     {"role": "assistant", "content": "Hola, soy Isabella, asistente virtual de Tecnology Support. ¿Qué le pasó a su iPhone 12 Pro?"}]


def _r(msg, hist=H):
    return asyncio.run(cotizar(msg, hist)) or ""


def test_typos():
    assert norm("Cambio de displey") == "Cambio de display"
    assert norm("el vidrio se rompió") == "el cristal se rompió"
    assert "vidrio" in norm("el vidrio de la cámara") or "cristal de la cámara" in norm("el vidrio de la cámara")
    assert "vidrio trasero" in norm("vidrio trasero roto")


def test_displey_cotiza_3_calidades():
    r = _r("Cambio de displey")
    assert "$1,400" in r and "$2,100" in r and "$3,400" in r and "2,900" not in r, r


def test_vidrio_cotiza_3_calidades():
    r = _r("El vidrio se rompió y tiene mancha negra", H + [
        {"role": "user", "content": "Cambio de displey"}, {"role": "assistant", "content": "¿Vidrio roto?"}])
    assert "$1,400" in r and "$2,100" in r and "$3,400" in r, r


def test_guardia_reemplaza_cifra_inventada():
    r = asyncio.run(guardia("Para el iPhone 12 Pro el cambio de display cuesta **$2,900 MXN**", "El vidrio se rompió", H))
    assert "$1,400" in r and "$2,100" in r and "$3,400" in r and "2,900" not in r, r


def test_guardia_respeta_precio_valido_y_otros_servicios():
    ok = "El display original del iPhone 12 Pro cuesta $2,100 MXN"
    assert asyncio.run(guardia(ok, "display", H)) == ok
    ps5 = "El mantenimiento de PS5 cuesta $1,400"
    assert asyncio.run(guardia(ps5, "mantenimiento ps5", H)) == ps5
    sin_precio = "¿Del display del iPhone 12 Pro?"
    assert asyncio.run(guardia(sin_precio, "display", H)) == sin_precio
