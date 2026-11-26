"""Escenarios de `captura-apunta-a-la-v2`: solo se publica una jornada terminada.

Existe por el 24 de noviembre de 2026: GitHub disparó las tres ventanas de la noche del 23 con ocho horas de
retraso (6:43, 7:10 y 7:32 de Madrid). La de las 7:32 encontró en la tabla un resultado de la jornada de ese día,
que se estaba jugando, y la publicó con su palabra. Nadie pudo jugar ese día sin saberla.

La primera guarda cerraba la mañana entera, y GitHub siguió llegando tarde (entre las 4:56 y las 6:05 el 25 y el
26): dos noches sin resumen. Ahora la mañana publica la jornada de ayer y deja fuera todo lo de hoy.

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
def test_el_disparo_tardio_de_las_7_32_publica_la_de_ayer_sin_nada_de_hoy(monkeypatch):
    """El 25 y el 26 de noviembre GitHub disparó las tres ventanas entre las 4:56 y las 6:05: sin mañana, no salía nada."""
    import post_ranking

    techos = []
    monkeypatch.setattr(
        post_ranking, "leer_la_palabra", lambda jornada, filas: techos.append((jornada, max(f["wordle_id"] for f in filas)))
    )
    codigo, capturas, subidas = publicar(CON_UNO_DE_HOY, a_las("2026-11-24", "07:32"))

    assert codigo == 0
    assert len(subidas) == 1 and "#1782" in subidas[0][0], "la jornada de ayer, nunca la que se está jugando"
    assert "1783" not in subidas[0][1], "nada de la jornada de hoy en el texto"
    assert techos == [(1782, 1782)], "la palabra se busca con la jornada de ayer como techo, no la de hoy"


# @scenarios solo-se-publica-una-jornada-terminada
@pytest.mark.parametrize("hora", ["12:00", "15:00", "19:59"])
def test_fuera_de_las_ventanas_no_se_publica_nada(hora):
    _, capturas, subidas = publicar(AYER, a_las("2026-11-24", hora))

    assert not subidas and not capturas, hora


# @scenarios solo-se-publica-una-jornada-terminada
@pytest.mark.parametrize("hora", ["00:40", "05:34", "11:59"])
def test_hasta_mediodia_se_publica_la_de_ayer(hora):
    _, _, subidas = publicar(AYER, a_las("2026-11-24", hora))

    assert len(subidas) == 1 and "#1782" in subidas[0][0], hora


# @scenarios solo-se-publica-una-jornada-terminada
def test_por_la_noche_se_publica_la_jornada_de_hoy():
    codigo, _, subidas = publicar(CON_UNO_DE_HOY, a_las("2026-11-24", "23:00"))

    assert codigo == 0
    assert len(subidas) == 1 and "#1783" in subidas[0][0]


# @scenarios solo-se-publica-una-jornada-terminada
def test_pasada_la_medianoche_se_publica_la_de_ayer_aunque_alguien_haya_compartido_la_nueva():
    con_la_nueva = CON_UNO_DE_HOY + [fila(1784, "2026-11-25", "Madrugador")]
    _, _, subidas = publicar(con_la_nueva, a_las("2026-11-25", "00:40"))

    assert len(subidas) == 1 and "#1783" in subidas[0][0], "la de ayer, aunque llegue tarde"
    assert "1784" not in subidas[0][1] and "Madrugador" not in subidas[0][1]


# @scenarios solo-se-publica-una-jornada-terminada
def test_sin_resultados_de_ayer_por_la_manana_no_se_publica_la_de_hoy():
    solo_hoy = [fila(1783, "2026-11-24", "Richi")]
    _, capturas, subidas = publicar(solo_hoy, a_las("2026-11-24", "07:32"))

    assert not subidas and not capturas


# @scenarios solo-se-publica-una-jornada-terminada
def test_sin_resultados_del_dia_no_se_publica_otro():
    """Por la noche sin ningún resultado de hoy no se cuela el de ayer otra vez."""
    _, _, subidas = publicar(AYER, a_las("2026-11-24", "23:00"))

    assert not subidas


# @scenarios solo-se-publica-una-jornada-terminada
def test_por_la_manana_la_charla_es_la_de_ayer_y_acaba_a_medianoche(monkeypatch):
    """El canal se lee hasta la medianoche de Madrid: la charla de esta mañana es de la jornada en juego."""
    import post_ranking

    pedidas = []
    monkeypatch.setattr(post_ranking, "leer_el_canal", lambda jornada, hasta=None: pedidas.append(hasta))
    publicar(AYER, a_las("2026-11-24", "07:32"))
    publicar(CON_UNO_DE_HOY, a_las("2026-11-24", "23:00"))

    assert pedidas == [a_las("2026-11-24", "00:00"), None]


# @scenarios solo-se-publica-una-jornada-terminada
def test_leer_el_canal_con_hasta_no_pide_nada_posterior(monkeypatch):
    import post_ranking
    import senales

    llamadas, desdes = [], []

    class Cliente:
        def conversations_history(self, **kwargs):
            llamadas.append(kwargs)
            return {"messages": []}

        def auth_test(self):
            return {"user_id": "BOT"}

    monkeypatch.setattr(post_ranking, "SLACK_TOKEN", "x")
    monkeypatch.setattr(post_ranking, "CHANNEL_ID", "C")
    monkeypatch.setattr(senales, "senales_del_dia", lambda mensajes, **kw: desdes.append(kw["desde"]))
    medianoche = a_las("2026-11-24", "00:00")
    post_ranking.leer_el_canal(1782, cliente=Cliente(), hasta=medianoche)

    assert llamadas[0]["latest"] == str(medianoche.timestamp())
    assert desdes == [a_las("2026-11-23", "00:00").timestamp()]


# @scenarios solo-se-publica-una-jornada-terminada
def test_el_borde_le_pasa_al_flujo_la_hora_de_madrid():
    """La guarda solo protege si `main()` le da el reloj: sin él, `publicar` no sabe qué hora es."""
    import post_ranking

    fuente = inspect.getsource(post_ranking.main)
    assert "publicar(ahora=" in fuente
    assert "Europe/Madrid" in inspect.getsource(post_ranking) and "MADRID" in fuente
