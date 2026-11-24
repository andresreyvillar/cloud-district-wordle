"""Escenarios de `captura-apunta-a-la-v2`: solo se publica una jornada terminada.

Existe por el 24 de noviembre de 2026: GitHub disparó las tres ventanas de la noche del 23 con ocho horas de
retraso (6:43, 7:10 y 7:32 de Madrid). La de las 7:32 encontró en la tabla un resultado de la jornada de ese día,
que se estaba jugando, y la publicó con su palabra. Nadie pudo jugar ese día sin saberla.

**Nada de esto publica.** La captura y la subida son dobles.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
from zoneinfo import ZoneInfo

import pytest

MADRID = ZoneInfo("Europe/Madrid")
CAPTURA_FALSA = "/tmp/no-existe-captura.png"


def fila(jornada: int, fecha: str, nombre: str = "Ana") -> dict:
    return {"wordle_id": jornada, "player_name": nombre, "score": 3, "date": fecha, "pattern": None}


AYER = [fila(1782, "2026-11-23"), fila(1782, "2026-11-23", "Bea")]
CON_UNO_DE_HOY = AYER + [fila(1783, "2026-11-24", "Richi")]


def a_las(dia: str, hora: str) -> dt.datetime:
    return dt.datetime.fromisoformat(f"{dia}T{hora}").replace(tzinfo=MADRID)


def publicar(filas, ahora, mensajes=()):
    import post_ranking

    capturas, subidas = [], []

    async def captura(objetivo):
        capturas.append(objetivo)
        return CAPTURA_FALSA

    codigo = asyncio.run(post_ranking.publicar(
        capturar=captura,
        subir=lambda ruta, texto, titulo, canal=None: subidas.append((titulo, texto)) or True,
        resultados=filas,
        leer_mensajes=lambda: list(mensajes),
        ahora=ahora,
    ))
    return codigo, capturas, subidas


@pytest.fixture(autouse=True)
def sin_resumen(monkeypatch):
    """El resumen compuesto lee el canal y otros servicios; aquí solo importa qué jornada sale."""
    monkeypatch.delenv("RESUMEN_COMPUESTO", raising=False)


# @scenarios solo-se-publica-una-jornada-terminada
def test_el_disparo_tardio_de_las_7_32_no_publica_la_jornada_que_se_esta_jugando():
    codigo, capturas, subidas = publicar(CON_UNO_DE_HOY, a_las("2026-11-24", "07:32"))

    assert codigo == 0, "no publicar a deshoras no es un fallo"
    assert not subidas, "ni la jornada de hoy ni la de ayer: es de día y se está jugando"
    assert not capturas, "ni siquiera se saca la captura"


# @scenarios solo-se-publica-una-jornada-terminada
@pytest.mark.parametrize("hora", ["02:00", "07:32", "12:00", "19:59"])
def test_fuera_de_las_ventanas_no_se_publica_nada(hora):
    _, _, subidas = publicar(AYER, a_las("2026-11-24", hora))

    assert not subidas, hora


# @scenarios solo-se-publica-una-jornada-terminada
def test_por_la_noche_se_publica_la_jornada_de_hoy():
    codigo, _, subidas = publicar(CON_UNO_DE_HOY, a_las("2026-11-24", "23:00"))

    assert codigo == 0
    assert len(subidas) == 1 and "#1783" in subidas[0][0]


# @scenarios solo-se-publica-una-jornada-terminada
def test_pasada_la_medianoche_se_publica_la_de_ayer_si_nadie_ha_compartido_la_nueva():
    _, _, subidas = publicar(CON_UNO_DE_HOY, a_las("2026-11-25", "00:40"))
    assert len(subidas) == 1 and "#1783" in subidas[0][0], "la de ayer, aunque llegue tarde"

    con_la_nueva = CON_UNO_DE_HOY + [fila(1784, "2026-11-25", "Madrugador")]
    _, capturas, subidas = publicar(con_la_nueva, a_las("2026-11-25", "00:40"))
    assert not subidas and not capturas, "ya hay resultados de la nueva: la captura la enseñaría"


# @scenarios solo-se-publica-una-jornada-terminada
def test_sin_resultados_del_dia_no_se_publica_otro():
    """Por la noche sin ningún resultado de hoy no se cuela el de ayer otra vez."""
    _, _, subidas = publicar(AYER, a_las("2026-11-24", "23:00"))

    assert not subidas


# @scenarios solo-se-publica-una-jornada-terminada
def test_el_borde_le_pasa_al_flujo_la_hora_de_madrid():
    """La guarda solo protege si `main()` le da el reloj: sin él, `publicar` no sabe qué hora es."""
    import post_ranking

    fuente = inspect.getsource(post_ranking.main)
    assert "publicar(ahora=" in fuente
    assert "Europe/Madrid" in inspect.getsource(post_ranking) and "MADRID" in fuente
