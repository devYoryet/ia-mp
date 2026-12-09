"""Mercado Público: API pública (listado y detalle) y acta de adjudicación del portal.

API (https://api.mercadopublico.cl, ticket en MP_API_TICKET):
  * listado por día: licitaciones.json?fecha=DDMMYYYY&estado=adjudicada
    Medido 2026-09-16 sobre agosto 2026: 6.239 licitaciones, de las cuales 23
    NO estaban en listado_api (el listado diario del portal las perdió). Es la
    segunda fuente del listado.
  * detalle: licitaciones.json?codigo=X trae Items con su Adjudicacion.
    Sirve para detectar actas INCOMPLETAS: ítems que la API informa
    adjudicados y que no están en la BD. Al revés no: la API a veces no trae
    la adjudicación de ítems ya adjudicados (medido 2026-09-16: 2026-35-LR26
    "Adjudicada" con 0 ítems en la API y 84 en el acta; otras cambiaban de una
    consulta a otra). En agosto 2026, 0 de 872 actas tenían ítems solo en la API.
  * Responde 429 si las llamadas van seguidas: pausa MP_API_PAUSA (6 s) y
    espera creciente ante 429.

Acta (portal): mismo parseo que licitacionesAdjudicadasOptimizado.py (Windows),
con una diferencia a propósito: si falla un ítem, la licitación NO se marca
completa (antes se hacía `continue` y quedaba estado=1 con el acta a medias).
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import requests
from bs4 import BeautifulSoup

from cierre_adj.bd import COLS_LICITACIONES

API = "https://api.mercadopublico.cl/servicios/v1/publico/licitaciones.json"
PORTAL = "https://www.mercadopublico.cl"
PAUSA_API = float(os.getenv("MP_API_PAUSA", "6"))
TIMEOUTS_PORTAL = tuple(int(x) for x in os.getenv("ADJ_TIMEOUTS_POR_INTENTO", "30,90,180").split(","))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")
# Cabeceras de navegador para el portal. Medido 2026-11-06 en el container:
# con el User-Agent propio de requests ("python-requests/2.34.2") el portal
# devuelve 403 en TODAS las actas (80 intentos seguidos del 1 al 6 de noviembre,
# ni una descarga); con estas cabeceras, HTTP 200 en el mismo segundo. Hasta
# mediados de octubre el 403 no existía (el 1-oct se bajaron 333 actas sin un
# solo 403): Mercado Público empezó a filtrar por User-Agent.
CABECERAS_PORTAL = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-CL,es;q=0.9",
}

# Proxy residencial (el mismo de 2Captcha que usa el RPA diario del clásico:
# PROXY_USERNAME_BASE / PROXY_PASSWORD / PROXY_GATEWAY en el .env). Solo se usa
# cuando el portal rechaza la IP del servidor (HTTP 403/429). El rechazo es un
# estrangulamiento por IP, no dice nada de la licitación. Medido 2026-12-09
# 12:51, las mismas 3 fichas pedidas a la vez desde 4 IP: prime y clásico (sin
# actividad previa) 6 de 6 bien; gestor_oc y otra IP que venían pidiendo fichas,
# 3 de 6 con 403 en 0,04 s, intercalados con respuestas buenas a los segundos.
# Llega en ráfagas (21, 24 y 25-nov; 1, 6, 7 y 9-dic). Sin sesión fija, el proxy
# entrega una IP nueva por petición; cada región es un intento.
PROXY_BASE = os.getenv("PROXY_USERNAME_BASE", "").strip()
PROXY_CLAVE = os.getenv("PROXY_PASSWORD", "").strip()
PROXY_GATEWAY = os.getenv("PROXY_GATEWAY", "").strip()
PROXY_REGIONES = tuple(x.strip() for x in os.getenv("MP_PROXY_REGIONES", "cl,ar,pe").split(",") if x.strip())
# Con proxy: tras un rechazo, la IP directa descansa estos minutos (insistir
# contra el estrangulamiento lo alarga). Sin proxy: se espera esto entre
# reintentos; 5 s no alcanzaba (9-dic: 21 rechazos seguidos en 90 s).
MIN_SIN_DIRECTO = float(os.getenv("MP_MIN_SIN_DIRECTO", "3"))
PAUSA_BLOQUEO = float(os.getenv("MP_PAUSA_BLOQUEO", "20"))

_ultima_llamada = 0.0
_directo_bloqueado_hasta = 0.0
uso_proxy = {"bloqueos": 0, "paginas_por_proxy": 0, "fallos_proxy": 0}


class ErrorAPI(Exception):
    pass


def _ticket() -> str:
    t = os.getenv("MP_API_TICKET", "").strip()
    if not t:
        raise ErrorAPI("Falta MP_API_TICKET en el .env")
    return t


def _api(params: str, intentos: int = 6) -> dict:
    global _ultima_llamada
    url = f"{API}?{params}&ticket={_ticket()}"
    ultimo = None
    for i in range(1, intentos + 1):
        espera = PAUSA_API - (time.monotonic() - _ultima_llamada)
        if espera > 0:
            time.sleep(espera)
        _ultima_llamada = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            ultimo = exc
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(15 * i)
                continue
            raise ErrorAPI(f"HTTP {exc.code} en {params}") from exc
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            ultimo = exc
            time.sleep(10 * i)
    raise ErrorAPI(f"API sin respuesta tras {intentos} intentos ({params}): {ultimo}")


def listado_adjudicadas(dia: str) -> set[str]:
    """Códigos adjudicados que la API informa para `dia` ('YYYY-MM-DD')."""
    a, m, d = dia.split("-")
    datos = _api(f"fecha={d}{m}{a}&estado=adjudicada")
    return {x["CodigoExterno"].strip() for x in datos.get("Listado", []) if x.get("CodigoExterno")}


def detalle(codigo: str) -> dict | None:
    """Resumen del detalle de la API: estado, fecha de adjudicación y ítems.

    Devuelve None si la API no conoce el código."""
    datos = _api(f"codigo={codigo}")
    listado = datos.get("Listado") or []
    if not listado:
        return None
    lic = listado[0]
    items = (lic.get("Items") or {}).get("Listado") or []
    return {
        "codigo": codigo,
        "estado": lic.get("Estado"),
        "fecha_adjudicacion": ((lic.get("Fechas") or {}).get("FechaAdjudicacion") or "")[:10] or None,
        "items": len(items),
        # Número de ítem (Correlativo) de los que la API informa adjudicados. Se
        # repite cuando un ítem tiene varias líneas: se compara como conjunto.
        "adjudicados": sorted({int(float(it["Correlativo"])) for it in items
                               if it.get("Adjudicacion") and (it["Adjudicacion"] or {}).get("RutProveedor")
                               and it.get("Correlativo") is not None}),
        # (Correlativo, código ONU, RUT adjudicado). El Correlativo de la API NO es
        # el número de ítem del acta: la API conserva la numeración original (con
        # huecos y otro orden) y el acta numera por posición (medido 2026-10-13:
        # 4172-20-L126 API 1..66 sin el 12, acta 1..65). La V4 compara por
        # (código ONU, RUT), que no depende de la numeración.
        "adjudicaciones": sorted({(int(float(it["Correlativo"])), clave_onu(it.get("CodigoProducto")),
                                   (it["Adjudicacion"]["RutProveedor"] or "").rstrip().upper())
                                  for it in items
                                  if it.get("Adjudicacion") and (it["Adjudicacion"] or {}).get("RutProveedor")
                                  and it.get("Correlativo") is not None}),
    }


def clave_onu(codigo) -> str:
    """Código ONU comparable entre la API (entero) y el acta (texto)."""
    txt = str(codigo if codigo is not None else "").strip()
    try:
        return str(int(float(txt)))
    except ValueError:
        return txt


# ------------------------------------------------------------------ portal ---

class SinActa(Exception):
    """El portal no publica acta de adjudicación ni de deserción (aún)."""


class ErrorTemporal(Exception):
    """Red, timeout o 5xx: se reintenta en la próxima corrida."""


class Bloqueado(ErrorTemporal):
    """El portal rechaza nuestra IP (403/429) y tampoco se pudo por proxy.

    No es un intento sobre la licitación: no cuenta para darla por no
    descargable (no_abren.py) ni suma a listado_api.intentos."""


def proxy_configurado() -> bool:
    return bool(PROXY_BASE and PROXY_CLAVE and PROXY_GATEWAY)


def _proxies(region: str) -> dict:
    usuario = urllib.parse.quote(f"{PROXY_BASE}-region-{region}", safe="")
    url = f"http://{usuario}:{urllib.parse.quote(PROXY_CLAVE, safe='')}@{PROXY_GATEWAY}"
    return {"http": url, "https": url}


def nueva_sesion() -> requests.Session:
    """Sesión para el portal, siempre con cabeceras de navegador.

    requests.Session() nace con su propio User-Agent, así que un setdefault()
    NO lo reemplaza: hay que asignarlo. Ese era el bug del 403 de noviembre.
    """
    sesion = requests.Session()
    sesion.headers.update(CABECERAS_PORTAL)
    return sesion


def _html(url: str, sesion: requests.Session) -> BeautifulSoup:
    """Página del portal. IP directa primero; si el portal la bloquea (403/429),
    por proxy. Lanza SinActa (404), Bloqueado (403/429 también por proxy, o sin
    proxy configurado) o ErrorTemporal (red, timeout, 5xx)."""
    global _directo_bloqueado_hasta
    con_proxy = proxy_configurado()
    ultimo, bloqueo = None, None
    if not con_proxy or time.monotonic() >= _directo_bloqueado_hasta:
        for n, t in enumerate(TIMEOUTS_PORTAL, 1):
            try:
                r = sesion.get(url, timeout=t)
            except requests.RequestException as exc:
                ultimo, bloqueo = exc, None
                time.sleep(3)
                continue
            if r.status_code == 404:
                raise SinActa("404 en el portal")
            if r.status_code in (403, 429):
                bloqueo = f"HTTP {r.status_code}"
                if con_proxy:
                    break                      # insistir no lo levanta: al proxy
                if n < len(TIMEOUTS_PORTAL):
                    time.sleep(PAUSA_BLOQUEO)  # sin proxy solo queda esperar e insistir
                continue
            if r.status_code >= 500:
                ultimo, bloqueo = f"HTTP {r.status_code}", None
                time.sleep(5)
                continue
            r.raise_for_status()
            return BeautifulSoup(r.text, "html.parser")
        if bloqueo is None:
            raise ErrorTemporal(f"portal sin respuesta: {ultimo}")
        uso_proxy["bloqueos"] += 1
        if not con_proxy:
            raise Bloqueado(f"portal bloquea la IP ({bloqueo}) y no hay proxy configurado (PROXY_* en el .env)")
        _directo_bloqueado_hasta = time.monotonic() + MIN_SIN_DIRECTO * 60
    else:
        bloqueo = "IP directa bloqueada hace poco"

    ultimo = None
    for region, t in zip(PROXY_REGIONES, TIMEOUTS_PORTAL + TIMEOUTS_PORTAL[-1:] * len(PROXY_REGIONES)):
        try:
            r = sesion.get(url, timeout=t, proxies=_proxies(region))
        except requests.RequestException as exc:
            uso_proxy["fallos_proxy"] += 1
            bloqueo = f"{bloqueo}; proxy {region}: {type(exc).__name__}"
            continue
        if r.status_code == 404:
            raise SinActa("404 en el portal")
        if r.status_code in (403, 429):
            bloqueo = f"{bloqueo}; proxy {region}: HTTP {r.status_code}"
            continue
        if r.status_code >= 500:
            # El portal respondió por una IP que no está bloqueada: es un error
            # real del acta, no un bloqueo.
            ultimo = f"HTTP {r.status_code} (por proxy {region})"
            time.sleep(5)
            continue
        r.raise_for_status()
        uso_proxy["paginas_por_proxy"] += 1
        return BeautifulSoup(r.text, "html.parser")
    if ultimo is not None:
        raise ErrorTemporal(f"portal sin respuesta: {ultimo}")
    raise Bloqueado(f"portal bloquea la IP: {bloqueo}"[:300])


def _texto(soup, id_):
    el = soup.find(id=id_)
    if el is None:
        raise ValueError(f"no está el campo {id_}")
    return el.get_text()


def _fecha_sql(txt: str, respaldo: str | None) -> str | None:
    try:
        return datetime.strptime(txt.strip(), "%d/%m/%Y %H:%M").strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return respaldo


def estado_ficha(soup) -> str:
    """Estado que muestra la ficha ('adjudicada', 'revocada', 'suspendida'…)."""
    img = soup.find(id="imgEstado")
    src = (img.get("src") or "") if img is not None else ""
    return src.rsplit("/", 1)[-1].rsplit(".", 1)[0].replace("_", " ") if src else ""


def ficha(licitacion: str, sesion: requests.Session | None = None) -> dict:
    """Nombre, estado y si la ficha enlaza un acta. Para el informe de actas que
    no abren: 2825-21-L126 llevaba 38 intentos y en la ficha figura revocada."""
    soup = _html(f"{PORTAL}/Procurement/Modules/RFB/DetailsAcquisition.aspx?idlicitacion={licitacion}",
                 sesion or nueva_sesion())
    nombre = soup.find(id="lblNombreLicitacion")
    adjud = soup.find(id="imgAdjudicacion")
    return {"nombre": " ".join(nombre.get_text(" ").split()) if nombre is not None else "",
            "estado": estado_ficha(soup),
            "enlaza_acta": bool(adjud is not None and adjud.has_attr("href"))}


def descargar_acta(licitacion: str, fecha_respaldo: str, sesion: requests.Session | None = None) -> dict:
    """Descarga y parsea el acta. No escribe en la BD.

    Devuelve {'estado': 'adjudicada'|'desierta'|'sin_items', 'filas': [tuplas en
    el orden de COLS_LICITACIONES], 'items': n, 'items_con_error': [..]}.
    Lanza SinActa, Bloqueado o ErrorTemporal."""
    sesion = sesion or nueva_sesion()
    sesion.headers.update(CABECERAS_PORTAL)
    soup = _html(f"{PORTAL}/Procurement/Modules/RFB/DetailsAcquisition.aspx?idlicitacion={licitacion}", sesion)

    desierta = soup.find(id="imgDesercion")
    if desierta is not None and desierta.has_attr("href"):
        return {"estado": "desierta", "filas": [], "items": 0, "items_con_error": []}
    adjud = soup.find(id="imgAdjudicacion")
    if adjud is None or not adjud.has_attr("href"):
        estado = estado_ficha(soup)
        raise SinActa("Sin acta de adjudicación ni deserción" + (f" (estado en MP: {estado})" if estado else ""))

    link_acta = PORTAL + adjud["href"]
    acta = _html(link_acta, sesion)
    try:
        fecha_pub = _texto(acta, "lblPublishDateShow")
        fecha_cierre = _texto(acta, "lblEndDateShow")
        fecha_adj = _texto(acta, "lblTitlePorcDateDesc")
        generales = {
            "ADQUISICION": licitacion,
            "CLIENTE": _texto(acta, "lblOrgDemRazonSocialDesc"),
            "RUT": _texto(acta, "lblOrgDemRUTDesc"),
            "DIRECCION": _texto(acta, "lblOrgDemDireccionDesc"),
            "COMUNA": _texto(acta, "lblOrgDemComunaDesc"),
            "REGION": _texto(acta, "lblOrgDemCiudadDesc"),
            "FECHAPUBLICACION": fecha_pub,
            "FECHACIERRE": fecha_cierre,
            "FECHAADJUDICACION": fecha_adj,
            "FECHASQL": _fecha_sql(fecha_adj, fecha_respaldo),
            "FECHASQLCIERRE": _fecha_sql(fecha_cierre, None),
            "FECHASQLPUBLICACION": _fecha_sql(fecha_pub, None),
            "LINK_ACTA": link_acta,
        }
    except ValueError as exc:
        raise ErrorTemporal(f"acta con formato inesperado: {exc}") from exc

    n_items = len(acta.find_all(id="rptBids_"))
    filas: list[tuple] = []
    con_error: list[str] = []
    for idx in range(n_items):
        ctl = f"{idx + 2:02d}"
        try:
            pre = f"grdItemOC_ctl{ctl}_ucAward_"
            item = {
                "PRODUCTO": _texto(acta, f"{pre}_lblNumber"),
                "CODONU": _texto(acta, f"{pre}lblCodeonu"),
                "DESCONU": _texto(acta, f"{pre}_LblSchemaTittle"),
                "ESPCOMPRADOR": _texto(acta, f"{pre}lblDescription"),
                "CANTIDAD": _texto(acta, f"{pre}_LblRBICuantityNumber"),
                "NUMPROD": _texto(acta, f"{pre}_lblNumber"),
            }
            tabla = acta.find(id=f"{pre}gvLines")
            if tabla is None:
                continue  # ítem sin ofertas: igual que el script original
            for tr in tabla.find_all("tr", {"class": ["cssPRCGridViewAltRow", "cssPRCGridViewRow"]}):
                tds = tr.find_all("td")
                proveedores = tds[0].text.strip()
                monto = tds[2].text
                fila = {
                    **generales, **item,
                    "PROVEEDORES": proveedores,
                    "RUTPROVEEDORES": proveedores.split()[0],
                    "RAZONSOCIALPROVEEDORES": proveedores.split(" ", 1)[1] if len(proveedores) > 12 else None,
                    "ESPECIFICACIONPROVEEDORES": tds[1].text.strip(),
                    "MONTOUNITARIOPROVEEDOR": monto.split()[1],
                    "CANTADJUDICADA": tds[3].text,
                    "NETOADJUDICADO": tds[4].text,
                    "ESTADO": tds[5].text.strip(),
                    "TIPOMONEDA": monto.split()[0],
                    "SUCURSALPROVEEDOR": None,
                    "DESCRIPCION": f"{item['ESPCOMPRADOR']} {tds[1].text.strip()}",
                }
                filas.append(tuple(fila[c] for c in COLS_LICITACIONES))
        except (ValueError, IndexError) as exc:
            con_error.append(f"ítem {ctl}: {exc}")
    return {
        "estado": "adjudicada" if filas else "sin_items",
        "filas": filas,
        "items": n_items,
        "items_con_error": con_error,
    }
