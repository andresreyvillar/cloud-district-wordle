"""Publica en el canal la captura del ranking con su comentario.

Slices: `medallas-en-el-resumen-diario` (lo que dice el mensaje) y `captura-apunta-a-la-v2` (de dónde sale
la imagen y a dónde lleva el enlace).

**Este módulo escribe en Slack delante de todo el grupo.** Los tests no lo ejecutan: le pasan dobles.
"""

import asyncio
import datetime as dt
import json
import os
import urllib.request
import re
import sys
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from supabase import create_client

from badges import texto_de_medallas
from calendario import es_ultimo_laborable_del_mes
from podio import DESDE_TRES_COMPETICIONES
from podio import texto as texto_de_la_victoria
from resumen import bloque_ultima_jornada, resumen_del_dia
from seasons import TEMPORADA_CERO, temporada_de

load_dotenv()

#: Las columnas que necesita el resumen. `pattern` entra porque sin ella ninguna medalla de figura podría
#: anunciarse jamás: el dato no llegaría y el fallo sería silencioso.
COLUMNAS = "slack_user_id,player_name,wordle_id,score,date,pattern,created_at"

# Configuración
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID")
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")


@dataclass(frozen=True)
class Objetivo:
    """De dónde se saca la captura: **los tres datos van juntos a propósito**.

    Cambiar solo la URL dejaba el workflow esperando quince segundos un `.summary-cards` que la v2 no tiene,
    y el resumen sin publicar. Yendo juntos, el estado roto —URL de una web con selectores de la otra— deja
    de ser expresable.
    """

    nombre: str
    url: str
    espera: str   # el selector que confirma que la página ya tiene datos
    captura: str  # el que se fotografía


#: El subdominio de Workers. **Es de la cuenta de Cloudflare, no de cada Worker**: cambiarlo renombra el
#: host de todos los Workers de la cuenta a la vez y **la URL anterior deja de resolver**, sin redirección.
#: Está aquí, una sola vez, porque el renombrado tiene que poder hacerse sin dejarse una URL a medias — que
#: es la forma en que este proyecto se ha equivocado ya tres veces (docs/lecciones.md, 2026-08-07).
SUBDOMINIO = "clouddistrict"


def _url(worker: str) -> str:
    return f"https://{worker}.{SUBDOMINIO}.workers.dev/"


#: El podio de una temporada cerrada, para el mensaje de cierre de mes. La URL lleva el mes: no es un objetivo
#: fijo como los otros, así que se construye con `objetivo_del_podio`.
RUTA_DEL_PODIO = "/2/t/{temporada}"


def objetivo_del_podio(temporada: str) -> Objetivo:
    """De dónde se fotografía el podio de un mes cerrado.

    Reutiliza la web en lugar de dibujar el podio aquí: es el mismo que el grupo ve en la pestaña de la
    temporada, así que la imagen del mensaje y la página no pueden decir cosas distintas.
    """
    return Objetivo(
        nombre=f"podio-{temporada}",
        url=_url("cloud-district-wordle").rstrip("/") + RUTA_DEL_PODIO.format(temporada=temporada),
        espera=".podio-card",
        captura=".podio",
    )


OBJETIVOS: dict[str, Objetivo] = {
    "v1": Objetivo(
        nombre="v1",
        url=_url("cloud-district-wordle"),
        espera=".summary-cards",
        captura=".container",
    ),
    "v2": Objetivo(
        nombre="v2",
        # La v2 no es otro host: es /2/ del mismo Worker (decisión del 2026-08-07, ver worker/index.js).
        url=_url("cloud-district-wordle") + "2/",
        # Se fotografía **el titular y el podio**, no la página entera. El texto del mensaje ya lleva el
        # marcador y el álbum, así que capturar `.liga` los repetía —y una tira de marcador, logros, álbum
        # y estadísticas llega a Slack como una miniatura ilegible. El titular es lo que la imagen aporta:
        # quién lidera, por cuánto, y las tiras del podio de un vistazo.
        #
        # Se espera **al mismo selector que se fotografía**: esperar a uno y capturar otro deja la puerta
        # abierta a fotografiar algo a medio pintar.
        espera=".hero",
        captura=".hero",
    ),
}

#: El objetivo por defecto es **lo que está desplegado**. El corte a la v2 lo decide esta variable de
#: entorno, no un despliegue de código: `CAPTURA_OBJETIVO=v2` y el grupo deja de ver la v1.
OBJETIVO_POR_DEFECTO = "v1"


def resumen_activo() -> bool:
    """Si el mensaje lleva el resumen compuesto.

    **Apagado por defecto, y a propósito.** Mergear a `main` cambia lo que el cron ejecuta esa misma tarde,
    así que un resumen encendido por defecto significaría que el grupo ve un mensaje nuevo sin que nadie lo
    haya decidido. El interruptor sigue el patrón que ya usa `CAPTURA_OBJETIVO`: se enciende cambiando una
    variable del repositorio, no desplegando código.

        RESUMEN_COMPUESTO=1   el mensaje lleva jugador del día, obra, top 5, álbum y comentarios
    """
    return os.environ.get("RESUMEN_COMPUESTO", "").strip().lower() in ("1", "true", "si", "sí")


def objetivo_de_captura() -> Objetivo:
    """El objetivo configurado. Uno desconocido **aborta**.

    Caer en el objetivo por defecto ante una errata dejaría el bot publicando la web vieja indefinidamente
    sin que nadie se entere, que es la clase de fallo silencioso que esta fase existe para quitar.
    """
    nombre = os.environ.get("CAPTURA_OBJETIVO", OBJETIVO_POR_DEFECTO)
    if nombre not in OBJETIVOS:
        print(
            f"Error: CAPTURA_OBJETIVO={nombre!r} no existe. Objetivos: {', '.join(OBJETIVOS)}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return OBJETIVOS[nombre]

#: PostgREST devuelve 1000 filas por página: hay que paginar de forma explícita.
#: Contar sobre una sola página ya produjo una cifra falsa una vez (docs/lecciones.md).
PAGINA = 1000


def leer_resultados():
    """Todos los resultados, paginando. Devuelve [] si no hay credenciales de Supabase."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        print("Aviso: sin credenciales de Supabase, el resumen va sin medallas.", file=sys.stderr)
        return []
    cliente = create_client(SUPABASE_URL, SUPABASE_KEY)
    filas, desplazamiento = [], 0
    while True:
        pagina = (
            cliente.table("wordle_results")
            .select(COLUMNAS)
            .order("wordle_id")
            .range(desplazamiento, desplazamiento + PAGINA - 1)
            .execute()
            .data
        )
        if not pagina:
            return filas
        filas.extend(pagina)
        if len(pagina) < PAGINA:
            return filas
        desplazamiento += PAGINA


#: El título de la imagen lleva el mes celebrado: es la marca que hace posible no repetir el mensaje.
TITULO_DEL_PODIO = "Podio del mes 🏆 · {temporada}"

#: Páginas de historial que se leen para saber si el mes ya se celebró. Cada página son 30 mensajes.
#:
#: Solo la usa la victoria, que busca una publicación de esa misma noche. **El cierre de mes del día 1 ya no
#: cuenta mensajes**: lee por fecha (`desde`), porque con cinco páginas el podio de septiembre se republicó el
#: 7 de octubre de 2026 —estaba en la posición 153— cuando el canal pasó de 17 mensajes al día a 37.
PAGINAS_DE_HISTORIA = 5




def ya_celebrado(mensajes: list[dict], temporada: str) -> bool:
    """Si el canal ya tiene el podio de ese mes.

    Se busca **la marca del mes** dentro del título y no el título entero: Slack devuelve el emoji convertido
    a su código corto, y comparar el título completo es justo el fallo que publicó el resumen por triplicado
    los días 28 y 29 de agosto de 2026.
    """
    marca = re.compile(re.escape(f"· {temporada}") + r"(?!\d)")
    for mensaje in mensajes:
        if not mensaje.get("bot_id"):
            continue
        for fichero in mensaje.get("files") or []:
            if marca.search(fichero.get("title") or ""):
                return True
    return False


def leer_juego():
    """Los niveles y las marcas del SuperWordleBros, para su podio en el resumen.

    **Si falla, el resumen sale igual sin el juego**: es un podio entre tres, y perder el mensaje entero por él
    sería peor que publicarlo sin él. Lee con la misma función que la materialización, así que el podio del
    canal y el bloque de la web salen de los mismos datos.
    """
    if not (SUPABASE_URL and SUPABASE_KEY):
        return [], []
    try:
        from materialize_seasons import leer_juego as leer

        return leer(create_client(SUPABASE_URL, SUPABASE_KEY))
    except Exception as error:  # noqa: BLE001 — cualquier fallo de lectura deja el resumen sin el juego
        # El tipo y no el error entero: el log del workflow es público, como el repositorio.
        print(f"SuperWordleBros: el resumen va sin su podio ({type(error).__name__})", file=sys.stderr)
        return [], []


#: Días que se leen del canal. **Treinta y no uno**, y no es por capricho: con la ventana del día solo se
#: puede decir «hoy ha abierto X», nunca «como de costumbre», porque una apertura suelta no dice nada de la
#: costumbre de nadie. Treinta días son unas dos páginas de `conversations.history` — barato para lo que
#: aporta— y **no se persiste nada**: los mensajes se descartan al publicar.
#:
#: Lo que es de hoy y lo que es histórico se separa **por el número de puzzle que declara cada mensaje**, no
#: por su fecha: `senales_del_dia` recibe la jornada y filtra.
VENTANA_EN_DIAS = 30


#: Dónde se clasifica el hilo. **Sin proveedor cableado**: entra por entorno, en formato OpenAI-compatible,
#: que es el que hablan Groq, Cerebras, Mistral, OpenRouter y el endpoint compatible de Gemini.
#:
#: Se eligió así después de tropezar: el plan era GitHub Models con el `GITHUB_TOKEN` del propio workflow y
#: sin secreto nuevo, y al comprobarlo contra la API resultó estar **retirado desde el 30 de julio de 2026**
#: —devuelve 410—. Atar el repositorio a otro proveedor concreto repetiría el error dentro de un año.
#:
#: **Sin `IA_API_KEY` esto no se llama.** El resumen sale entonces exactamente como hoy, así que la función
#: vive apagada hasta que alguien decida el proveedor y añada el secreto: mandar la conversación del canal a
#: un tercero es una decisión, no un efecto secundario de mergear.
IA_API_URL = os.environ.get("IA_API_URL")
IA_API_KEY = os.environ.get("IA_API_KEY")
IA_MODELO = os.environ.get("IA_MODELO")

#: Lo que se espera a un servicio de fuera antes de publicar sin él. El marcador no puede depender de que
#: alguien conteste.
ESPERA_DE_LA_IA = 20

#: Cuánto se lee de la respuesta como mucho. Lo que se espera es un objeto JSON de seis claves.
TOPE_DE_RESPUESTA = 64 * 1024

#: Plazo **total** de la clasificación, en segundos. Es una cifra distinta de `ESPERA_DE_LA_IA` porque miden
#: cosas distintas, y confundirlas costó un comentario falso en este mismo fichero: el `timeout` de `urlopen`
#: es por operación de socket, así que un servidor que gotee un byte cada 19 segundos no lo dispara nunca.
#: Medido: con `timeout=2` y un byte por segundo, la lectura bloqueó **40 segundos**, veinte veces el plazo
#: declarado. A escala real serían horas, y el marcador del día se publica DESPUÉS de esto.
#:
#: Por eso la petición va en un hilo demonio y se la espera con plazo: si no llega, se abandona y se publica
#: sin ella. Un hilo demonio no retiene el proceso al salir.
PLAZO_TOTAL_DE_LA_IA = 25


def clasifica_el_hilo(jornada: int, mensajes=None, cliente=None, nombres=()):
    """De qué iba el hilo del día, o `None`. **Best-effort: nunca lanza.**

    Slice: `voz-de-la-jornada`. Es el **borde** (§10): aquí se hace la red y de aquí sale un objeto que viaja
    por parámetro a funciones puras.

    Lo que sale hacia fuera es la transcripción **anonimizada** —participantes numerados, ningún nombre ni
    identificador— y lo que vuelve se valida contra el esquema antes de tocar nada. Cualquier fallo devuelve
    `None` y el resumen se publica sin la frase del hilo.
    """
    import urllib.request

    from tono import (INSTRUCCION, INTENSIDAD_MAXIMA, TONOS, con_autor, hilo_a_clasificar,
                      interpreta, transcripcion)

    if not (IA_API_URL and IA_API_KEY and IA_MODELO and SLACK_TOKEN and CHANNEL_ID):
        return None
    # **TLS obligatorio.** La clave viaja en una cabecera `Authorization`; con `http://` iría en claro por la
    # red de un runner de GitHub. Es una variable de configuración, no una entrada hostil, pero el coste de
    # equivocarse al escribirla es una credencial expuesta.
    if not IA_API_URL.startswith("https://"):
        print("clasificación del hilo: IA_API_URL tiene que ser https", file=sys.stderr)
        return None
    try:
        from extract_slack import contexto_tls

        cli = cliente or WebClient(token=SLACK_TOKEN, ssl=contexto_tls())
        if mensajes is None:
            mensajes = cli.conversations_history(channel=CHANNEL_ID, limit=200).get("messages", [])
        cabecera = hilo_a_clasificar(mensajes, jornada)
        if cabecera is None:
            return None
        hilo = cli.conversations_replies(channel=CHANNEL_ID, ts=cabecera["ts"], limit=100)
        # Los nombres del grupo se le pasan **para taparlos**, no para usarlos: la gente se llama por su
        # nombre en los hilos, y sin esto salían en claro hacia la API.
        texto = transcripcion(
            hilo.get("messages", [])[1:], autor=cabecera.get("user"), nombres=nombres or ()
        )
        if not texto:
            return None

        cuerpo = json.dumps({
            "model": IA_MODELO,
            "temperature": 0,
            "messages": [
                {"role": "system",
                 "content": INSTRUCCION.format(tonos=", ".join(TONOS), maxima=INTENSIDAD_MAXIMA)},
                {"role": "user", "content": texto},
            ],
        }).encode()
        peticion = urllib.request.Request(
            IA_API_URL,
            data=cuerpo,
            headers={"Authorization": f"Bearer {IA_API_KEY}", "Content-Type": "application/json"},
        )
        devuelto = _con_plazo(peticion)
        if devuelto is None:
            return None
        return con_autor(interpreta(_json_del_modelo(devuelto)), cabecera.get("user"))
    except Exception as error:  # noqa: BLE001 — el resumen se publica igual, sea cual sea el fallo
        # **Solo el tipo de excepción.** Los logs de Actions de este repositorio son públicos y por aquí
        # viajan dos credenciales. Misma regla que en `leer_el_canal`.
        print(f"clasificación del hilo: {type(error).__name__}", file=sys.stderr)
        return None


class _SinRedirecciones(urllib.request.HTTPRedirectHandler):
    """Un `301` no se sigue. **Seguirlo se lleva la clave a otro host.**

    `urllib` reenvía la cabecera `Authorization` cuando el redirect cambia de dominio —`requests` la corta,
    `urllib` no—. Comprobado con dos servidores locales: el segundo recibió el `Bearer` entero. Un endpoint
    caducado, comprometido, o una URL mal escrita bastan para regalar la credencial, y el `except` de arriba
    se lo tragaría en silencio.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _con_plazo(peticion):
    """La respuesta del modelo, o `None` si no llega a tiempo. **Plazo total, no por socket.**"""
    import threading
    import urllib.request

    caja: dict = {}

    def pedir():
        try:
            abridor = urllib.request.build_opener(_SinRedirecciones)
            with abridor.open(peticion, timeout=ESPERA_DE_LA_IA) as respuesta:
                caja["json"] = json.loads(respuesta.read(TOPE_DE_RESPUESTA))
        except Exception as error:  # noqa: BLE001 — el hilo no puede tumbar la publicación
            caja["error"] = type(error).__name__

    hilo = threading.Thread(target=pedir, daemon=True)
    hilo.start()
    hilo.join(PLAZO_TOTAL_DE_LA_IA)
    if hilo.is_alive():
        print("clasificación del hilo: no llegó a tiempo", file=sys.stderr)
        return None
    if "error" in caja:
        print(f"clasificación del hilo: {caja['error']}", file=sys.stderr)
        return None
    return caja.get("json")


def _json_del_modelo(devuelto: dict) -> str | None:
    """El contenido de la respuesta, tal cual. Validarlo es cosa de `interpreta`.

    Se recorta lo que envuelva el JSON en un bloque de código, que es la desviación que más repiten los
    modelos pequeños y la única que se le perdona: todo lo demás lo rechaza el esquema.
    """
    try:
        crudo = devuelto["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(crudo, str):
        return None
    crudo = crudo.strip()
    if crudo.startswith("```"):
        crudo = crudo.split("```")[1] if "```" in crudo[3:] else crudo[3:]
        crudo = crudo[4:] if crudo.startswith("json") else crudo
    return crudo.strip()


def leer_el_canal(jornada: int | None = None, cliente=None, hasta=None):
    """Los mensajes del día en el canal, para derivar las señales. **Best-effort: nunca lanza.**

    Slice: `voz-de-la-jornada`. Es el **borde** del sistema (§10): aquí se hace la red y se lee el reloj, y lo
    que sale de aquí va por parámetro a funciones puras.

    Un canal que no responde no puede impedir que se publique el marcador, así que cualquier fallo devuelve
    `None` y el resumen sale con lo que sepa la tabla. Se avisa por `stderr` para que quede en el log del
    workflow en lugar de desaparecer.
    """
    import datetime as dt

    from senales import senales_del_dia

    if not (SLACK_TOKEN and CHANNEL_ID):
        return None
    try:
        from extract_slack import contexto_tls

        ahora = dt.datetime.now(dt.timezone.utc)
        desde = (ahora - dt.timedelta(days=VENTANA_EN_DIAS)).timestamp()
        # La charla se acota al día; las aperturas usan la ventana entera. Sin esto, un hilo de hace tres
        # semanas se publicaba como «el hilo del día».
        desde_hoy = ahora.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        # **Publicado por la mañana, el día es el de ayer** (`hasta` = la medianoche de Madrid): la charla de
        # esta mañana ya es de la jornada que se está jugando.
        extra = {}
        if hasta is not None:
            desde_hoy = (hasta - dt.timedelta(days=1)).timestamp()
            extra = {"latest": str(hasta.timestamp())}
        cli = cliente or WebClient(token=SLACK_TOKEN, ssl=contexto_tls())
        mensajes, cursor = [], None
        while True:
            respuesta = cli.conversations_history(
                channel=CHANNEL_ID, limit=200, cursor=cursor, oldest=str(desde), **extra
            )
            mensajes += respuesta.get("messages", [])
            cursor = (respuesta.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return senales_del_dia(
            mensajes,
            bot=(cli.auth_test() or {}).get("user_id"),
            jornada=jornada,
            desde=desde_hoy,
        )
    except Exception as error:  # noqa: BLE001 — el resumen se publica igual, sea cual sea el fallo
        # **Solo el tipo de excepción.** Este repositorio es público, así que los logs de Actions también lo
        # son. El token viaja en una cabecera y no debería aparecer en el texto de un error, pero «no debería»
        # no es garantía suficiente cuando el coste de equivocarse es un token del bot expuesto para siempre.
        print(
            f"Aviso: no se han podido leer las señales del canal ({type(error).__name__}).",
            file=sys.stderr,
        )
        return None


def temporada_del_resumen(resultados) -> str:
    """La temporada a la que pertenece la última jornada, **según el modelo**.

    Recortar la fecha (`str(fecha)[:7]`) funciona solo mientras toda temporada sea un `AAAA-MM`. Con la
    temporada 0 devuelve un identificador que no existe, y las medallas del día salen calculadas sobre una
    temporada vacía.

    Es la **tercera** aparición de esta causa raíz: ya mordió en `badges._de_la_temporada` —181 jornadas sin
    una sola medalla— y en la web, donde `/datos` decía que contaban 70 de 1543 filas. `seasons.temporada_de`
    es la única definición.
    """
    jornada = max(fila["wordle_id"] for fila in resultados)
    fecha = next(f["date"] for f in resultados if f["wordle_id"] == jornada)
    return temporada_de(fecha)


def seccion_de_medallas(resultados):
    """La sección de medallas del mensaje, o cadena vacía.

    La jornada y la temporada se derivan **de los datos**, no del reloj: es el borde del sistema
    (§10 del protocolo), y así el texto es reproducible con los mismos resultados.
    """
    if not resultados:
        return ""
    jornada = max(fila["wordle_id"] for fila in resultados)
    return texto_de_medallas(resultados, temporada_del_resumen(resultados), jornada)


def comentario(
    seccion_medallas: str,
    objetivo: Objetivo,
    resultados=None,
    senales=None,
    palabra=None,
    tono=None,
    niveles=None,
    marcas=None,
) -> str:
    """El texto que acompaña a la captura.

    El enlace es **el del objetivo que se ha fotografiado**: mandar una foto de una web y un enlace a otra
    es la forma más rápida de que nadie se fíe de ninguna de las dos.

    `resultados` es opcional para no romper a quien solo quiera la cabecera y el enlace; con ellos, el
    mensaje lleva además el resumen de la jornada (slice `resumen-diario-compuesto`).
    """
    partes = ["¡Aquí tenéis el ranking actualizado! 🔥"]
    if resultados and resumen_activo():
        jornada = max(fila["wordle_id"] for fila in resultados)
        cuerpo = resumen_del_dia(
            resultados, temporada_del_resumen(resultados), jornada,
            senales=senales, palabra=palabra, tono=tono, niveles=niveles, marcas=marcas,
        )
        if cuerpo:
            partes.append(cuerpo)
    # Las medallas NO van tras el interruptor. Se intentó, y rompía dos tests de
    # `medallas-en-el-resumen-diario`: son comportamiento especificado de un slice aceptado, y apagarlas por
    # la puerta de atrás sería cambiar una spec sin cambiarla. Consecuencia declarada: al mergear, las
    # medallas empiezan a salir en el canal — que es el fallo que ese slice arregla.
    if seccion_medallas:
        partes.append(seccion_medallas)
    partes.append(f"Podéis ver todas las estadísticas detalladas aquí:\n👉 {objetivo.url}")
    return "\n\n".join(partes)

async def capture_ranking(objetivo: Objetivo) -> str:
    """La captura del objetivo. Cada objetivo trae sus selectores."""
    # Import diferido: la captura necesita un navegador, pero componer el mensaje no.
    from playwright.async_api import async_playwright

    print(f"Iniciando navegador para captura de {objetivo.nombre}...")
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": 1280, "height": 800})

        print(f"Cargando {objetivo.url}...")
        await page.goto(objetivo.url)

        # El selector confirma que la página ya tiene datos, no solo que ha cargado.
        await page.wait_for_selector(objetivo.espera, timeout=15000)
        # Margen para que terminen de dibujarse los gráficos **y, en la v2, las animaciones de las cifras**.
        # Esto segundo no es un extra: medido, en el instante en que `.hero` aparece el podio muestra «3,48»
        # donde la instantánea dice «3,57», porque el contador está a mitad de subida. A los 200 ms ya son
        # correctas y la animación entera dura 900. Sin esta espera, el bot publicaría en el canal una imagen
        # con cifras que no existen. **No recortar por debajo de un segundo.**
        await asyncio.sleep(3)

        ruta = "ranking_snapshot.png"
        contenedor = await page.query_selector(objetivo.captura)
        if contenedor is None:
            # Sin esto, un selector que no encaja daba `AttributeError: 'NoneType' has no attribute
            # 'screenshot'`, que no dice qué faltaba ni en qué página.
            raise RuntimeError(
                f"no se encontró {objetivo.captura!r} en {objetivo.url} — nada que fotografiar"
            )
        await contenedor.screenshot(path=ruta)

        await browser.close()
        print("Captura realizada con éxito.")
        return ruta


#: El título de la captura **lleva la jornada**, y por eso se puede saber si ya se publicó.
#:
#: Es la señal más barata que existe aquí: no hace falta guardar estado en ninguna parte ni consultar el
#: reloj, basta con mirar si el canal ya tiene una captura de esta jornada. Se prefirió a comparar fechas
#: porque una publicación muy retrasada puede cruzar la medianoche UTC —el 26 de agosto el cron llegó con
#: 2h11m de retraso por una caída de Actions— y ahí la comparación por fecha diría que no se publicó.
TITULO_DE_LA_CAPTURA = "Ranking Wordle del Día 🏆 · #{jornada}"

#: Lo que se busca en el título para saber si ya se publicó. **No se compara el título entero.**
#:
#: Slack devuelve el emoji convertido a su código corto: se envía «Ranking Wordle del Día 🏆 · #1694» y
#: `conversations.history` devuelve «Ranking Wordle del Día :trophy: · #1694». Comparando el título completo
#: la igualdad nunca se cumplía, así que la guarda no detectaba nada y las tres ventanas del cron publicaban:
#: el grupo recibió el resumen **por triplicado** los días 28 y 29 de agosto de 2026.
#:
#: El test que debía cazarlo construía el mensaje falso llamando a `titulo_de`, así que coincidía por
#: construcción y nunca ejercitó la ida y vuelta real.
MARCA_DE_JORNADA = "· #{jornada}"


def titulo_de(jornada: int | None) -> str:
    """El título de la captura de una jornada. Sin jornada, el de siempre."""
    if jornada is None:
        return "Ranking Wordle del Día 🏆"
    return TITULO_DE_LA_CAPTURA.format(jornada=jornada)


def ya_publicada(mensajes: list[dict], jornada: int | None) -> bool:
    """Si el canal ya tiene la captura de esta jornada, buscando **la marca** y no el título entero.

    **Función pura**: entran los mensajes y la jornada, sale un sí o un no. Lo que la hace verificable sin
    tocar Slack, y lo que permite fijar en un test que no se republica.

    Existe porque el 26 de agosto el grupo recibió el mismo resumen dos veces: se lanzó a mano al ver que el
    cron de las 17:00 no había corrido, y el programado llegó 26 minutos después. La protección tiene que
    estar aquí y no en el criterio de quien lo lanza.
    """
    if jornada is None:
        return False
    # La marca no puede ir seguida de otra cifra: `· #1694` es prefijo de `· #16940`, y una búsqueda por
    # subcadena daría por publicada una jornada que no lo está. Lo cazó su propio test.
    marca = re.compile(re.escape(MARCA_DE_JORNADA.format(jornada=jornada)) + r"(?!\d)")
    for mensaje in mensajes:
        if not mensaje.get("bot_id"):
            continue
        for fichero in mensaje.get("files") or []:
            if marca.search(fichero.get("title") or ""):
                return True
    return False


def mensajes_recientes(
    limite: int = 30, cliente=None, canal: str | None = None, paginas: int = 1, desde: float | None = None
) -> list[dict]:
    """Los últimos mensajes del canal, para saber si ya se publicó. Un fallo de lectura devuelve vacío.

    El cliente entra por parámetro para poder doblarlo: sin eso, el repliegue ante un fallo de Slack era
    código sin cubrir —el test de arriba dobla `leer_mensajes` entero, así que nunca pasaba por aquí— y la
    prueba de mutación lo destapó.

    `paginas` existe porque **cuánta historia hace falta depende de qué se busca**: el resumen diario reconoce
    un mensaje publicado minutos antes y le basta una página, pero el cierre de mes tiene que reconocer uno de
    hasta siete días atrás. Con una sola página el podio de agosto se republicó tres días después: estaba en
    la posición 44 del historial y la ventana llegaba a la 30.

    `desde` lee **por fecha**: todo lo publicado desde ese instante, siguiendo el cursor hasta el final sin tope
    de páginas. Contar mensajes se queda corto cada vez que el grupo crece: el 7 de octubre de 2026 el podio de
    septiembre estaba en la posición 153 y las cinco páginas llegaban a la 150.

    Devolver vacío ante un fallo significa **publicar**: entre no publicar el resumen del día y arriesgar un
    duplicado si además el canal no responde, se elige publicar. Un canal caído no puede dejar al grupo sin
    mensaje.
    """
    try:
        cli = cliente if cliente is not None else WebClient(token=SLACK_TOKEN)
        mensajes: list[dict] = []
        cursor = None
        pedidas = 0
        while desde is not None or pedidas < max(1, paginas):
            respuesta = cli.conversations_history(
                channel=canal or CHANNEL_ID,
                limit=limite,
                **({"cursor": cursor} if cursor else {}),
                **({"oldest": str(desde)} if desde is not None else {}),
            )
            pedidas += 1
            mensajes += respuesta.get("messages") or []
            cursor = (respuesta.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return mensajes
    except SlackApiError as error:
        print(f"No se pudo leer el canal para comprobar duplicados: {error}", file=sys.stderr)
        return []


def para_slack(texto: str) -> str:
    """El texto escapado como pide la API de Slack para mensajes: `&`, `<` y `>`.

    **Los nombres son nombres de perfil de Slack**, que cualquiera puede cambiar: sin esto, alguien llamado
    `<!channel>` haría que el resumen avisara a todo el canal, y `<https://…|texto>` colaría un enlace firmado por
    el bot. Ningún texto del bot usa esos caracteres a propósito, así que escapar el mensaje entero no cambia
    nada más.
    """
    return texto.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def upload_to_slack(file_path: str, texto: str, titulo: str, canal: str | None = None) -> bool:
    """Sube la captura. Devuelve si se ha publicado: el que llama decide qué hacer con el fallo.

    `canal` permite publicar en otro distinto del habitual —el cierre de mes va también a un canal con más
    gente—. Se publica **subiendo un fichero con comentario** y no con `chat.postMessage` porque el token del
    bot tiene `files:write` y no `chat:write`: el mensaje sin imagen no es una opción disponible.
    """
    client = WebClient(token=SLACK_TOKEN)
    destino = canal or CHANNEL_ID
    try:
        print(f"Subiendo captura a Slack (Canal: {destino})...")
        client.files_upload_v2(
            channel=destino,
            file=file_path,
            title=titulo,
            initial_comment=para_slack(texto),
        )
        print("Imagen publicada correctamente.")
        return True
    except SlackApiError as e:
        print(f"Error subiendo a Slack: {e.response['error']}", file=sys.stderr)
        return False


def leer_la_palabra(jornada: int | None, filas: list[dict]):
    """La palabra de la jornada y su significado, o `None`. Envuelto: un fallo no impide publicar.

    Se le pasa la **última jornada de la tabla** como techo, que es lo que impide leer por delante: pedir una
    palabra que el grupo aún no ha jugado devuelve `None` aunque esté en el fichero.
    """
    if jornada is None or not filas:
        return None
    from palabra import palabra_del_dia

    try:
        return palabra_del_dia(jornada, max(fila["wordle_id"] for fila in filas))
    except Exception as error:  # noqa: BLE001 — la palabra es un adorno; el resumen no depende de ella
        print(f"palabra del día: se publica sin ella ({error})", file=sys.stderr)
        return None


async def publicar_la_victoria(filas, jornada, temporada, capturar, subir, leer_mensajes, leer_el_juego=None):
    """La noche del último día laborable del mes: la victoria **en lugar del resumen** (decisión del dueño).

    Lleva el título del podio del mes, así que el cron del día 1 la encuentra y no la repite, y las reintentonas
    de esta misma noche tampoco. Debajo va lo esencial de la última jornada, que es la que decidió el mes.
    Devuelve `None` si no hay podio que enseñar: entonces sale el resumen de siempre.
    """
    if ya_celebrado(leer_mensajes(paginas=PAGINAS_DE_HISTORIA), temporada):
        print(f"la victoria de {temporada} ya está publicada: no se repite")
        return 0
    # El juego solo hace falta desde que se coronan los tres campeones: antes, ni se lee.
    leer_el_juego = leer_el_juego or leer_juego
    niveles, marcas = leer_el_juego() if temporada >= DESDE_TRES_COMPETICIONES else ([], [])
    jornada_final = bloque_ultima_jornada(filas, temporada, jornada, leer_la_palabra(jornada, filas))
    cuerpo = texto_de_la_victoria(filas, temporada, jornada, niveles, marcas, ultima_jornada=jornada_final)
    if not cuerpo:
        return None

    try:
        ruta = await capturar(objetivo_del_podio(temporada))
    except Exception as error:  # noqa: BLE001 — cualquier fallo de navegador es un fallo de publicación
        print(f"error capturando la victoria de {temporada}: {error}", file=sys.stderr)
        return 1
    publicado = subir(ruta, cuerpo, TITULO_DEL_PODIO.format(temporada=temporada))
    if os.path.exists(ruta):
        os.remove(ruta)
    return 0 if publicado else 1


#: La hora del grupo. Las ventanas de publicación se piensan en Madrid, no en UTC.
MADRID = ZoneInfo("Europe/Madrid")

#: **Solo se publica una jornada terminada.** El 24 de noviembre de 2026 GitHub disparó las tres ventanas de la
#: noche anterior con ocho horas de retraso; la de las 7:32 encontró en la tabla un resultado de la jornada de ese
#: día —que se estaba jugando— y la publicó con su palabra. La jornada se elegía por los datos (la última de la
#: tabla) y no por el reloj. Ahora: desde las 20:00 se publica la de hoy; antes de las 12:00, la de ayer, con todo
#: lo de jornadas posteriores fuera del mensaje; a cualquier otra hora, nada.
#:
#: La mañana estuvo cerrada dos días (hasta las 2:00) y GitHub siguió llegando tarde: el 25 y el 26 disparó las tres
#: ventanas entre las 4:56 y las 6:05, y no salió ningún resumen. Por eso la mañana publica la de ayer en lugar de
#: callarse, y lo que protege la palabra de hoy es recortar las filas, no negarse.
HORA_DE_PUBLICAR = 20
HORA_LIMITE_TARDIA = 12


def jornada_a_publicar(filas: list[dict], ahora: dt.datetime) -> tuple[int | None, str | None]:
    """La jornada que se puede publicar a esta hora de Madrid, o `None` y por qué no.

    **Función pura**: el reloj entra por parámetro (§10), así se prueba la madrugada sin esperarla.
    """
    if not filas:
        return None, "no hay resultados"
    ahora = ahora.astimezone(MADRID)
    hoy = ahora.date()
    if ahora.hour >= HORA_DE_PUBLICAR:
        dia = hoy
    elif ahora.hour < HORA_LIMITE_TARDIA:
        dia = hoy - dt.timedelta(days=1)
    else:
        return None, f"fuera de la ventana de publicación ({ahora:%H:%M} en Madrid)"
    del_dia = [fila["wordle_id"] for fila in filas if str(fila["date"])[:10] == dia.isoformat()]
    if not del_dia:
        return None, f"no hay resultados de la jornada del {dia.isoformat()}"
    return max(del_dia), None


async def publicar(
    capturar=capture_ranking, subir=upload_to_slack, resultados=None, leer_mensajes=mensajes_recientes, ahora=None
) -> int:
    """El flujo de publicación, con la captura y la subida por parámetro para poder doblarlas.

    **Devuelve el código de salida.** Antes cualquier fallo se imprimía y la ejecución terminaba bien: el
    grupo dejaba de recibir el resumen y en Actions estaba todo verde.
    """
    objetivo = objetivo_de_captura()
    filas = leer_resultados() if resultados is None else resultados
    # Con el reloj (lo pasa `main`), solo una jornada terminada; sin reloj (los tests de siempre), la última.
    if ahora is not None:
        permitida, motivo = jornada_a_publicar(filas, ahora)
        if permitida is None:
            print(f"No se publica: {motivo}.")
            return 0
        # **Lo de jornadas posteriores no entra en nada**: ni en el texto, ni en las medallas, ni como techo de
        # la palabra. Es lo que impide que un disparo tardío enseñe la jornada que se está jugando.
        filas = [fila for fila in filas if fila["wordle_id"] <= permitida]
    # Por la mañana, el día del mensaje acaba a la medianoche de Madrid: lo de después es de la jornada en juego.
    hasta = None
    if ahora is not None and ahora.astimezone(MADRID).hour < HORA_LIMITE_TARDIA:
        hasta = ahora.astimezone(MADRID).replace(hour=0, minute=0, second=0, microsecond=0)
    jornada = max(fila["wordle_id"] for fila in filas) if filas else None

    # **El último día laborable del mes sale la victoria, no el resumen.** Con el resumen apagado, el
    # mensaje sigue siendo el de siempre: la victoria también va tras el interruptor.
    if jornada is not None and resumen_activo():
        fecha = next(fila["date"] for fila in filas if fila["wordle_id"] == jornada)
        temporada = temporada_del_resumen(filas)
        if temporada != TEMPORADA_CERO and es_ultimo_laborable_del_mes(fecha):
            codigo = await publicar_la_victoria(filas, jornada, temporada, capturar, subir, leer_mensajes)
            if codigo is not None:
                return codigo

    # **La comprobación va antes de la captura**, que es el paso caro: abrir un navegador para descubrir
    # después que no hay que publicar sería tirar medio minuto y un runner.
    # Sin jornada no se lee el canal: no hay nada que comparar, y una lectura de más es una llamada de red
    # que además metía a Slack dentro de los tests.
    if jornada is not None and ya_publicada(leer_mensajes(), jornada):
        print(f"La jornada {jornada} ya está publicada en el canal: no se republica.")
        return 0

    medallas = seccion_de_medallas(filas)
    print("Medallas de hoy:" if medallas else "Hoy no hay medallas nuevas.")
    if medallas:
        print(medallas)

    try:
        ruta = await capturar(objetivo)
    except Exception as error:  # noqa: BLE001 — cualquier fallo de navegador es un fallo de publicación
        print(f"Error capturando {objetivo.nombre}: {error}", file=sys.stderr)
        return 1

    # Las señales se leen **después** de la captura: es lo último que se necesita y lo más frágil, así que si
    # el canal no responde ya está todo lo demás listo para publicar.
    # La palabra se busca aquí, en el borde, y **nunca por delante de la jornada jugada**: el guardarraíl de
    # `palabra_de` recibe la última jornada de la tabla, así que no se puede leer por delante.
    palabra = leer_la_palabra(jornada, filas)
    # **Solo si el resumen está encendido.** Era un argumento y se evaluaba siempre, así que con el resumen
    # apagado la conversación del canal habría salido igualmente hacia un tercero para tirar el resultado.
    tono = (
        clasifica_el_hilo(jornada, nombres={fila["player_name"] for fila in filas})
        if resumen_activo()
        else None
    )
    niveles, marcas = leer_juego() if resumen_activo() else ([], [])
    publicado = subir(
        ruta,
        comentario(
            medallas,
            objetivo,
            filas,
            senales=leer_el_canal(jornada, hasta=hasta),
            palabra=palabra,
            tono=tono,
            niveles=niveles,
            marcas=marcas,
        ),
        titulo_de(jornada),
    )
    if os.path.exists(ruta):
        os.remove(ruta)
    return 0 if publicado else 1


async def main() -> int:
    if not SLACK_TOKEN or not CHANNEL_ID:
        print("Error: Faltan credenciales en el .env", file=sys.stderr)
        return 1
    return await publicar(ahora=dt.datetime.now(MADRID))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
