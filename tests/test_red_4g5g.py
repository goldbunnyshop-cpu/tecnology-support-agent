# tests/test_red_4g5g.py — Caso real dic 2026: Redmi Note 13 Pro mezclaba pantallas 4G y 5G
# y mostraba "Calidad original $900" de fórmula junto a la original real.
import asyncio
from agent.pricing import obtener_cotizacion_display


def _cot(marca, modelo):
    return asyncio.run(obtener_cotizacion_display(marca, modelo))


def test_sin_red_pregunta_4g_5g():
    r = _cot("XIAOMI", "redmi note 13 pro")
    assert "4G o 5G" in r and "$" not in r


def test_5g_sin_original_de_formula():
    r = _cot("XIAOMI", "redmi note 13 pro 5g")
    assert "$600" in r and "$1,728" in r
    assert "$900" not in r and "$1,608" not in r


def test_4g_solo_su_pantalla():
    r = _cot("XIAOMI", "redmi note 13 pro 4g")
    assert "$1,608" in r and "$1,728" not in r and "$900" not in r


def test_cliente_contesta_red_y_se_cotiza():
    from agent.brain import _intentar_respuesta_pricing_contextual as f
    h = [{"role": "user", "content": "¿Cuánto cuesta la reparación de pantalla?"},
         {"role": "assistant", "content": "¿De qué equipo necesita la reparación de pantalla?"}]
    q = asyncio.run(f("Sería para un redmi note 13 Pro", h))
    assert "4G o 5G" in q
    h += [{"role": "user", "content": "Sería para un redmi note 13 Pro"}, {"role": "assistant", "content": q}]
    r = asyncio.run(f("es 5g", h))
    assert "$1,728" in r and "$1,608" not in r and "$900" not in r


def test_sin_original_x3_mas_300_si_hay_oled_real():
    # Samsung A54: genérica $849 + "original" de fórmula $1,149 + OLED real $1,812 → sin el $1,149
    r = _cot("SAMSUNG", "A54")
    assert "$849" in r and "$1,812" in r and "$1,149" not in r
    # Sin original real (A05) se queda el piso 600/900
    r = _cot("SAMSUNG", "A05")
    assert "$600" in r and "$900" in r


def test_s23_ultra_lista_manual_con_glass():
    r = _cot("SAMSUNG", "S23 ULTRA")
    assert "$2,100" in r and "$4,250" in r and "Servicio de glass: $3,100" in r
    assert "tinta corrida" in r and "lunares" in r and "24 horas" in r


def test_s23_ultra_generica_pierde_huella():
    assert "Pierde la función de huella" in _cot("SAMSUNG", "S23 ULTRA")
