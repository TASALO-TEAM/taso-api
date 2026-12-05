"""Limitador de avisos a Telegram (incidente 2026-12-04: ~650 avisos por un cuelgue)."""

from src.services import alert_throttle as at


def setup_function(_):
    at.reset()


def test_primer_aviso_pasa_con_cero_suprimidos():
    assert at.check("k", now=1000.0) == 0


def test_repetidos_en_la_ventana_se_callan():
    at.check("k", now=1000.0)
    assert at.check("k", now=1001.0) is None
    assert at.check("k", now=1000.0 + at.WINDOW_S - 1) is None


def test_al_vencer_la_ventana_avisa_con_conteo():
    at.check("k", now=1000.0)
    for i in range(5):
        at.check("k", now=1001.0 + i)
    assert at.check("k", now=1000.0 + at.WINDOW_S) == 5
    # y la ventana se reinicia
    assert at.check("k", now=1000.0 + at.WINDOW_S + 1) is None


def test_tipos_distintos_son_independientes():
    assert at.check("a", now=1000.0) == 0
    assert at.check("b", now=1000.0) == 0


def test_misma_excepcion_mismo_inicio_de_mensaje_misma_clave():
    e1 = TimeoutError("QueuePool limit of size 3 overflow 2 reached, connection timed out 10.00")
    e2 = TimeoutError("QueuePool limit of size 3 overflow 2 reached, connection timed out 99.00")
    assert at.key_for(e1) == at.key_for(e2)
    assert at.key_for(e1) != at.key_for(ValueError("otra cosa"))


def test_tope_de_claves_no_crece_sin_limite():
    for i in range(at.MAX_KEYS + 50):
        at.check(f"k{i}", now=1000.0)
    assert len(at._state) <= at.MAX_KEYS
