"""Validaciones del cierre (SOLO LECTURA). Cada una devuelve un Resultado.

    V1 días del mes con listado diario descargado (monitoreo_descarga)
    V2 listado completo: lo que la API informa como adjudicado está en listado_api
    V3 actas: cada licitación del listado tiene filas en Licitaciones o una
       razón (desierta / sin ítems / sin acta publicada / el acta no abre en
       el portal tras varios intentos reales: ver no_abren.py)
    V4 actas completas: ítems adjudicados según la API == ítems 'Adjudicada'
       descargados (licitaciones que entran a consulta5 + las sin filas)
    V5 Licitaciones del mes: clásico == prime (filas por licitación)
    V6 resumen: 6 tablas, fórmula == clásico == prime
    V7 OC: consulta3 y consulta5 == regla calculada desde el clásico
    V8 prime: consulta5 == regla (incluye pactivo al día)
    V9 prime: fila del mes en test_matias.Fecha

Estados: ok · falla (bloquea el sello) · aviso (informa) · omitida.
"""

from __future__ import annotations

import calendar
import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cierre_adj import bd, mercadopublico as mp, no_abren, reglas


@dataclass
class Resultado:
    id: str
    titulo: str
    estado: str = "omitida"
    resumen: str = ""
    detalle: dict = field(default_factory=dict)

    def dict(self) -> dict:
        return asdict(self)


def _dias(mes: str, hasta: date | None = None) -> list[str]:
    anio, m = (int(x) for x in mes.split("-"))
    out = []
    for d in range(1, calendar.monthrange(anio, m)[1] + 1):
        dia = date(anio, m, d)
        if hasta and dia > hasta:
            break
        out.append(dia.isoformat())
    return out


# ------------------------------------------------------------------ V1 ---

def v1_dias_descargados(cn_c, mes: str) -> Resultado:
    r = Resultado("V1", "Listado diario descargado todos los días")
    ini, fin = bd.rango_mes(mes)
    hechos = {f.isoformat() for (f,) in bd.todos(
        cn_c, f"SELECT DISTINCT fecha_descarga FROM {bd.DB_ADJ}.monitoreo_descarga WHERE fecha_descarga BETWEEN %s AND %s",
        (ini, fin))}
    faltan = [d for d in _dias(mes, date.today()) if d not in hechos]
    r.estado = "ok" if not faltan else "falla"
    r.resumen = f"{len(hechos)} días con descarga" + (f"; faltan {len(faltan)}: {', '.join(faltan[:10])}" if faltan else "")
    r.detalle = {"dias_faltantes": faltan}
    return r


# ------------------------------------------------------------------ V2 ---

def api_listado_mes(mes: str, cache: Path | None = None, log=print) -> dict:
    """{dia: [códigos]} desde la API. Cachea en disco: 31 llamadas espaciadas
    tardan ~4 min y el panel no debe repetirlas en cada validación."""
    datos = {}
    if cache and cache.exists():
        try:
            datos = json.loads(cache.read_text())
        except (OSError, ValueError):
            datos = {}
    hoy = date.today()
    for dia in _dias(mes, hoy):
        # Días de hace menos de 7 días se vuelven a pedir: la API aún puede sumar.
        reciente = (hoy - date.fromisoformat(dia)).days < 7
        if dia in datos and not reciente:
            continue
        datos[dia] = sorted(mp.listado_adjudicadas(dia))
        log(f"   API {dia}: {len(datos[dia])} adjudicadas")
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(datos))
    return datos


def v2_listado_vs_api(cn_c, mes: str, api_mes: dict | None) -> Resultado:
    r = Resultado("V2", "Listado completo contra la API de Mercado Público")
    if api_mes is None:
        r.resumen = "sin consultar la API (usar 'validar con API')"
        return r
    codigos = {c for cods in api_mes.values() for c in cods}
    en_listado = set()
    for trozo in bd.trozos(sorted(codigos), 1000):
        marcas, vals = bd.en_lista(trozo)
        en_listado |= {x for (x,) in bd.todos(
            cn_c, f"SELECT licitacion FROM {bd.DB_ADJ}.listado_api WHERE licitacion IN ({marcas})", vals)}
    faltan = sorted(codigos - en_listado)
    r.estado = "ok" if not faltan else "falla"
    r.resumen = f"API {len(codigos)} licitaciones; faltan en listado_api: {len(faltan)}"
    r.detalle = {"faltan": faltan}
    return r


# ------------------------------------------------------------------ V3 ---

# Qué pendientes bloquean el sello lo decide no_abren.clasificar (función pura,
# medida contra el historial): un acta que no abre después de varios intentos
# reales en días distintos es un aviso, no una falla; los bloqueos de IP
# (403/429) no cuentan como intento ni tapan el diagnóstico anterior.
# Antes el umbral era "20 intentos" (~20 días): en noviembre 2026 una sola acta
# rota en el portal dejó el mes sin sello los 7 días de cron.


def estado_actas(cn_c, mes: str) -> dict:
    ini, fin = bd.rango_mes(mes)
    filas = bd.todos(
        cn_c,
        f"""SELECT l.licitacion, l.estado, COALESCE(l.intentos, 0),
                   EXISTS(SELECT 1 FROM {bd.DB_ADJ}.Licitaciones x WHERE x.ADQUISICION = l.licitacion)
            FROM {bd.DB_ADJ}.listado_api l WHERE l.fecha_descarga BETWEEN %s AND %s""",
        (ini, fin))
    pendientes = sorted({f[0] for f in filas if f[1] == 0 and not f[3]})
    intentos = {f[0]: f[2] for f in filas}
    # Historial solo de las pendientes, en una consulta aparte: como subconsulta
    # por fila (ORDER BY id DESC LIMIT 1) no usaba idx_licitacion y con 50.075
    # errores tardaba minutos (medido 2026-09-16).
    errores = no_abren.errores_de(cn_c, pendientes)
    diag = {x: no_abren.clasificar(x, errores[x], intentos[x]) for x in pendientes}
    return {
        "total": len(filas),
        "con_filas": [f[0] for f in filas if f[3]],
        # Mercado Público no publica el acta: no es un error nuestro, se reintenta.
        "sin_acta_en_mp": [x for x in pendientes if diag[x].categoria == "sin_acta"],
        # El acta falla en el portal en varios intentos de días distintos.
        "no_descargables": [{"licitacion": x, "intentos": diag[x].intentos_reales, "dias": diag[x].dias,
                             "bloqueos": diag[x].bloqueos, "ultimo_error": diag[x].ultimo_error}
                            for x in pendientes if diag[x].categoria == "no_abre"],
        "pendientes": [x for x in pendientes if diag[x].categoria == "pendiente"],
        "motivo_pendientes": {x: diag[x].motivo for x in pendientes if diag[x].categoria == "pendiente"},
        "marcadas_sin_filas": [f[0] for f in filas if f[1] != 0 and not f[3]],
        "pendientes_con_filas": [f[0] for f in filas if f[1] == 0 and f[3]],
    }


def v3_actas(cn_c, mes: str) -> Resultado:
    r = Resultado("V3", "Acta descargada para cada licitación del listado")
    e = estado_actas(cn_c, mes)
    r.detalle = {k: v for k, v in e.items() if k != "con_filas"}
    r.detalle["con_filas"] = len(e["con_filas"])
    # Muchas actas "que no abren" a la vez no son actas rotas: es el portal caído.
    exceso = len(e["no_descargables"]) > no_abren.TOPE_MES
    avisos = e["sin_acta_en_mp"] or e["marcadas_sin_filas"] or e["no_descargables"]
    r.estado = "falla" if (e["pendientes"] or exceso) else ("aviso" if avisos else "ok")
    r.resumen = (f"{e['total']} en listado; con acta {len(e['con_filas'])}; pendientes por error {len(e['pendientes'])}; "
                 f"sin acta publicada en MP {len(e['sin_acta_en_mp'])}; "
                 f"marcadas sin filas (desierta/sin ítems, se verifican en V4) {len(e['marcadas_sin_filas'])}")
    if e["pendientes"]:
        r.resumen += " [" + "; ".join(f"{x}: {e['motivo_pendientes'][x]}" for x in e["pendientes"][:5]) + "]"
    if e["no_descargables"]:
        r.resumen += ("; el acta no abre en el portal ("
                      + ("son demasiadas a la vez, bloquea el sello" if exceso else "no bloquea el sello") + "): "
                      + ", ".join(f"{x['licitacion']} ({x['intentos']} intentos en {x['dias']} días)"
                                  for x in e["no_descargables"][:10]))
    return r


# ------------------------------------------------------------------ V4 ---

def items_adjudicados_bd(cn_c, codigos) -> dict:
    """licitación -> {(número de ítem, código ONU, RUT)} de las filas 'Adjudicada'."""
    out: dict = {c: set() for c in codigos}
    for trozo in bd.trozos(sorted(codigos), 500):
        marcas, vals = bd.en_lista(trozo)
        for adq, num, onu, rut in bd.todos(
            cn_c,
            f"""SELECT DISTINCT ADQUISICION, NUMPROD, CODONU, RUTPROVEEDORES FROM {bd.DB_ADJ}.Licitaciones
                WHERE ESTADO = 'Adjudicada' AND ADQUISICION IN ({marcas})""",
            vals):
            if num is not None:
                out.setdefault(adq, set()).add((int(num), mp.clave_onu(onu), reglas.clave_rut(rut)))
    return out


def v4_actas_vs_api(cn_c, codigos: list[str], cache: Path | None = None, log=print, con_api: bool = True,
                    latido=None) -> Resultado:
    """Compara ítems adjudicados API vs BD. Las coincidencias se cachean (un acta
    completa no cambia) para no repetir ~900 llamadas en cada validación.

    Compara el multiconjunto (código ONU, RUT adjudicado), no el número de ítem:
    el Correlativo de la API no es la numeración del acta (ver
    mercadopublico.detalle). Por número daba 12 falsas incompletas en sep-2026,
    todas con la misma cantidad de ítems en la API y en la BD, que ninguna
    re-descarga arreglaba."""
    r = Resultado("V4", "Actas completas (ningún ítem adjudicado en la API falta en la BD)")
    if not con_api:
        r.resumen = "sin consultar la API (usar 'validar con API')"
        return r
    ok_previos: dict = {}
    if cache and cache.exists():
        try:
            ok_previos = json.loads(cache.read_text())
        except (OSError, ValueError):
            ok_previos = {}
    bd_items = items_adjudicados_bd(cn_c, codigos)

    def n_items(cod) -> int:
        return len({num for num, _, _ in bd_items.get(cod, ())})

    incompletas, no_api, api_atrasada, verificadas, renumeradas = [], [], [], 0, 0
    # En caché se guarda cuántos ítems adjudicados tenía la BD al verificar: si
    # cambia, se vuelve a consultar.
    pendientes = [c for c in codigos if ok_previos.get(c) != n_items(c)]
    log(f"   V4: {len(codigos)} licitaciones; {len(codigos) - len(pendientes)} ya verificadas antes; consulto {len(pendientes)} en la API")
    for i, cod in enumerate(pendientes, 1):
        try:
            det = mp.detalle(cod)
        except mp.ErrorAPI as exc:
            no_api.append({"codigo": cod, "error": str(exc)})
            continue
        if det is None:
            no_api.append({"codigo": cod, "error": "la API no la conoce"})
            continue
        filas_bd = bd_items.get(cod, set())
        api_claves = Counter((onu, rut) for _, onu, rut in det["adjudicaciones"])
        bd_claves = Counter((onu, rut) for _, onu, rut in filas_bd)
        faltan = api_claves - bd_claves
        if faltan:
            incompletas.append({"codigo": cod, "faltan": [f"{onu} {rut}" for onu, rut in sorted(faltan)][:50],
                                "api": sum(api_claves.values()), "bd": sum(bd_claves.values()),
                                "estado_api": det["estado"], "fecha_adjudicacion": det["fecha_adjudicacion"]})
        else:
            ok_previos[cod] = n_items(cod)
            verificadas += 1
            if set(det["adjudicados"]) != {num for num, _, _ in filas_bd}:
                renumeradas += 1
            if bd_claves - api_claves:
                api_atrasada.append({"codigo": cod, "api": sum(api_claves.values()), "bd": sum(bd_claves.values())})
        if i % 25 == 0:
            if cache:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(ok_previos))
            log(f"   V4: {i}/{len(pendientes)} consultadas, {len(incompletas)} con diferencias")
            if latido:
                latido()  # mantiene vivas las conexiones: el clásico corta a los 30 min sin uso
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(ok_previos))
    r.estado = "falla" if incompletas or no_api else ("aviso" if api_atrasada else "ok")
    r.resumen = (f"{len(codigos)} verificadas contra la API; con ítems adjudicados que faltan en la BD: {len(incompletas)}; "
                 f"sin respuesta de la API {len(no_api)}; "
                 f"la API aún no informa adjudicaciones que el acta sí tiene: {len(api_atrasada)}"
                 + (f"; completas con otra numeración de ítems que la API: {renumeradas}" if renumeradas else ""))
    r.detalle = {"incompletas": incompletas, "sin_api": no_api, "api_atrasada": api_atrasada}
    return r


# ------------------------------------------------------------------ V5 ---

def conteo_por_licitacion(cn, mes: str) -> dict:
    ini, fin = bd.rango_mes(mes)
    return dict(bd.todos(cn, f"""SELECT ADQUISICION, COUNT(*) FROM {bd.DB_ADJ}.Licitaciones
                                 WHERE FECHASQL BETWEEN %s AND %s GROUP BY ADQUISICION""", (ini, fin)))


def v5_prime_licitaciones(cn_c, cn_p, mes: str) -> Resultado:
    r = Resultado("V5", "Licitaciones del mes: clásico == prime")
    c, p = conteo_por_licitacion(cn_c, mes), conteo_por_licitacion(cn_p, mes)
    faltan = {k: (v, p.get(k, 0)) for k, v in c.items() if p.get(k, 0) < v}
    sobran = {k: (c.get(k, 0), v) for k, v in p.items() if v > c.get(k, 0)}
    # Readjudicadas: prime conserva la adjudicación anterior con otra FECHASQL y las
    # filas nuevas que repiten la clave UNICO no entran (medido: 425-2-LR25, prime
    # 71 filas de 2025-05 + 36 de 2026-03; clásico 71 de 2026-03). No falta nada del
    # mes en el total de la licitación: aviso, no falla.
    readjudicadas = {}
    ini, fin = bd.rango_mes(mes)
    for adq in list(faltan):
        total_p = bd.uno(cn_p, f"SELECT COUNT(*) FROM {bd.DB_ADJ}.Licitaciones WHERE ADQUISICION = %s", (adq,))[0]
        otras = bd.uno(cn_p, f"""SELECT COUNT(*) FROM {bd.DB_ADJ}.Licitaciones
                                 WHERE ADQUISICION = %s AND FECHASQL NOT BETWEEN %s AND %s""", (adq, ini, fin))[0]
        if otras and total_p >= faltan[adq][0]:
            readjudicadas[adq] = faltan.pop(adq)
    r.estado = "falla" if faltan else ("aviso" if sobran or readjudicadas else "ok")
    r.resumen = (f"clásico {sum(c.values())} filas / {len(c)} licitaciones; prime {sum(p.values())} / {len(p)}; "
                 f"licitaciones con filas de menos en prime {len(faltan)}; con filas de más {len(sobran)}; "
                 f"readjudicadas con la adjudicación anterior en prime {len(readjudicadas)}")
    r.detalle = {"faltan_en_prime": faltan, "sobran_en_prime": dict(list(sobran.items())[:50]),
                 "readjudicadas": readjudicadas}
    return r


# ------------------------------------------------------------------ V6 ---

def v6_resumen(cn_c, cn_p, mes: str, mes_cerrado: bool) -> Resultado:
    """mes_cerrado=True si `mes` es el mes que se está cerrando: ahí publicados y
    cerrados también deben calzar. En meses anteriores son foto y solo avisan."""
    r = Resultado("V6", "Resumen (6 tablas): fórmula == clásico == prime")
    fallas, avisos, tablas = [], [], {}
    for tabla, _col, _sin, foto in reglas.TABLAS_RESUMEN:
        esp = reglas.firma(reglas.resumen_esperado(cn_c, mes, tabla))
        cla = reglas.firma(reglas.resumen_actual(cn_c, mes, tabla))
        pri = reglas.firma(reglas.resumen_actual(cn_p, mes, tabla))
        t = {"clasico": reglas.comparar(esp, cla), "prime": reglas.comparar(cla, pri)}
        tablas[tabla] = t
        if not t["prime"]["iguales"]:
            fallas.append(f"{tabla}: prime distinto del clásico")
        if not t["clasico"]["iguales"]:
            (avisos if foto and not mes_cerrado else fallas).append(
                f"{tabla}: clásico ({t['clasico']['reales']}) distinto de la fórmula ({t['clasico']['esperadas']})")
    r.estado = "falla" if fallas else ("aviso" if avisos else "ok")
    r.resumen = "; ".join(fallas + avisos) or "las 6 tablas calzan"
    r.detalle = {"tablas": tablas, "avisos_foto": avisos}
    return r


# ------------------------------------------------------------ V7 / V8 ---

def esperado_consultas(cn_c, mes: str) -> dict:
    c3 = reglas.consulta3_esperado(cn_c, mes)
    c5 = reglas.consulta5_esperado(cn_c, c3)
    return {"c3": c3, "c5": c5, "firma_c3": reglas.firma_c3(c3), "firma_c5": reglas.firma_c5(c5)}


def v7_oc(cn_o, mes: str, esp: dict) -> Resultado:
    r = Resultado("V7", "OC: consulta3 y consulta5 == regla")
    c3 = reglas.comparar(esp["firma_c3"], reglas.firma_c3(reglas.consulta_actual(cn_o, "consulta3", mes)))
    c5 = reglas.comparar(esp["firma_c5"], reglas.firma_c5(reglas.consulta_actual(cn_o, "consulta5", mes)))
    r.estado = "ok" if c3["iguales"] and c5["iguales"] else "falla"
    r.resumen = f"consulta3 {c3['reales']}/{c3['esperadas']} (faltan {c3['faltan']}, sobran {c3['sobran']}); " \
                f"consulta5 {c5['reales']}/{c5['esperadas']} (faltan {c5['faltan']}, sobran {c5['sobran']})"
    r.detalle = {"consulta3": c3, "consulta5": c5}
    return r


def v8_prime_consulta5(cn_p, mes: str, esp: dict) -> Resultado:
    r = Resultado("V8", "Prime: consulta5 == regla (con pactivo al día)")
    c5 = reglas.comparar(esp["firma_c5"], reglas.firma_c5(reglas.consulta_actual(cn_p, "consulta5", mes)))
    r.estado = "ok" if c5["iguales"] else "falla"
    r.resumen = f"{c5['reales']} filas, esperadas {c5['esperadas']} (faltan {c5['faltan']}, sobran {c5['sobran']})"
    r.detalle = {"consulta5": c5}
    return r


# ------------------------------------------------------------------ V9 ---

def v9_fecha(cn_p, mes: str) -> Resultado:
    r = Resultado("V9", "Prime: mes en test_matias.Fecha")
    filas = bd.todos(cn_p, f"SELECT strNombreFecha FROM {bd.DB_TM}.Fecha WHERE datFecha = %s", (mes,))
    esperado = reglas.nombre_mes(mes)
    if not filas:
        r.estado, r.resumen = "falla", f"falta la fila '{esperado}'"
    elif len(filas) > 1:
        r.estado, r.resumen = "aviso", f"{len(filas)} filas para {mes}"
    elif filas[0][0] != esperado:
        r.estado, r.resumen = "aviso", f"nombre '{filas[0][0]}' (se esperaba '{esperado}')"
    else:
        r.estado, r.resumen = "ok", esperado
    return r


def resumen_estados(resultados: list[Resultado]) -> str:
    estados = {r.estado for r in resultados}
    return "falla" if "falla" in estados else ("aviso" if "aviso" in estados else "ok")


ZONA = ZoneInfo("America/Santiago")


def ahora() -> str:
    # Hora de Chile: el contenedor está en UTC y el panel muestra esta hora.
    return datetime.now(ZONA).replace(tzinfo=None).isoformat(timespec="seconds")
