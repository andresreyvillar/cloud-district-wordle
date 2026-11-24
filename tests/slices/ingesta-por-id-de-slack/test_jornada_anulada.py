"""Escenario de `ingesta-por-id-de-slack`: una jornada anulada se guarda con la puntuación fijada y sin cuadrícula.

Existe por el 24 de noviembre de 2026: un disparo tardío publicó por la mañana la palabra de la jornada 1783. El
dueño la anuló: todos cuentan 3 intentos y la cuadrícula no vale. Como la ingesta hace `upsert` y sobrescribe, un
cambio a mano en la tabla duraba hasta la siguiente sincronización: la regla tiene que vivir en la ingesta.
"""

from __future__ import annotations

import importlib.util
import pathlib

_vecino = importlib.util.spec_from_file_location(
    "test_ingesta_por_id", pathlib.Path(__file__).with_name("test_ingesta_por_id.py"))
_modulo = importlib.util.module_from_spec(_vecino)
_vecino.loader.exec_module(_modulo)
lote = _modulo.lote


# @scenarios una-jornada-anulada-cuenta-igual-para-todos
def test_la_jornada_anulada_se_guarda_con_tres_intentos_y_sin_cuadricula():
    from tools.add_results import JORNADAS_ANULADAS, filas_a_escribir

    assert JORNADAS_ANULADAS[1783] == 3
    resuelta_en_una, _ = filas_a_escribir(lote("U0ZGXL725", 1783, marcador="1", con_cuadricula=True))
    fallada, _ = filas_a_escribir(lote("U02TN4L9HEE", 1783, marcador="X"))

    for filas in (resuelta_en_una, fallada):
        assert filas[0]["score"] == 3 and filas[0]["pattern"] is None, filas[0]
        assert filas[0]["wordle_id"] == 1783 and filas[0]["slack_user_id"]


# @scenarios una-jornada-anulada-cuenta-igual-para-todos
def test_las_demas_jornadas_se_guardan_como_siempre():
    from tools.add_results import filas_a_escribir

    filas, _ = filas_a_escribir(lote("U0ZGXL725", 1784, marcador="2", con_cuadricula=True))

    assert filas[0]["score"] == 2 and filas[0]["pattern"]
