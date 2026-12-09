#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cierre Adjudicadas completo (módulo legacy /legacy/cierre-adjudicadas).

Cierra el MES ANTERIOR de licitaciones adjudicadas de Mercado Público y deja
clásico, OC y prime alineados, con validación fila a fila. Reemplaza la cadena
que corría desde un portátil Windows (cierre_adjudicadas/, servidor_cierre/).

Modos:
    validar      solo lectura, sin API (V1, V3, V5-V9)            ~2 min por mes
    validar-api  solo lectura + API de Mercado Público (V2, V4)    ~1,5 h la 1ª vez (cachea)
    cierre       escribe: listado, actas, prime, resumen, OC, consulta5, Fecha;
                 repara meses anteriores con diferencias y valida al final

Qué hace el cierre de un mes M (revisa M y los MESES_REVISION-1 anteriores):
    1. listado de M desde la API -> listado_api (lo que el portal no listó)
    2. actas pendientes de M; rezagadas de meses anteriores con tope de tiempo
    3. actas de M verificadas contra la API (las que entran a consulta5 y las
       marcadas sin filas); las incompletas se vuelven a bajar
    4. por mes: Licitaciones clásico -> prime; resumen (6 tablas en M; en meses
       anteriores solo lo que no calza); OC (consulta1/3/5) y consulta5 -> prime
       cuando no calza con la regla; fila en test_matias.Fecha
    5. validación final y reporte; sello .cierre_adjudicadas_<YYYYMM>.done si M
       queda sin fallas

Uso:
    python cierre_adjudicadas_completo.py --modo validar --mes 2026-08
    python cierre_adjudicadas_completo.py --modo cierre            # mes anterior
    python cierre_adjudicadas_completo.py --modo cierre --forzar   # ignora el sello

Cron en gestor_oc (el panel corre con network_mode: host para llegar al MySQL local;
`run --rm` y no `exec`: el restart de las 03:00 mata los procesos del panel):
    0 7 1-7 * * cd /opt/ia-mp && docker compose run -T --rm --no-deps panel python /app/cierre_adjudicadas_completo.py --modo cierre
    0 7 15  * * cd /opt/ia-mp && docker compose run -T --rm --no-deps panel python /app/cierre_adjudicadas_completo.py --modo cierre --forzar
Días 1 a 7: si el cierre del día 1 falla, el día siguiente lo reintenta solo;
con el sello escrito las corridas siguientes terminan al instante. La API ya
consultada queda en caché, así que un reintento no repite las ~3 h de la V4.
El día 15 repite el cierre del mes anterior: publicados y cerrados son una foto
del día en que se calculan; el batch histórico corría ~el 15 (medido: julio
2026 en tabla 4.511 proveedores = corte 15-08; con corte día 1 serían 2.073).
Correo técnico (correo.py) con FALLA, AVISO o caída; aviso a gerencia al cerrar.

Qué frena el sello (V3): solo las actas del mes aún sin evidencia. Un acta que
Mercado Público no publica, o que falla en el portal en varios intentos reales
de días distintos, es un aviso (cierre_adj/no_abren.py). Los bloqueos de IP
(403/429) no cuentan como intento: el portal se consulta por proxy cuando
bloquea la IP del servidor (PROXY_* en el .env). Histórico: actas_no_abren.py.

Salida: log en <LEGACY_TEMP_DIR>/cierre_adjudicadas.log (lo lee el panel),
copia en cierre_adjudicadas/logs/ y reporte JSON por mes en
cierre_adjudicadas/reportes/. Código: 0 sin fallas · 1 con fallas · 2 error.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

import correos
from cierre_adj import bd, correo, pasos, reglas, validaciones as v

TEMP_DIR = Path(os.getenv("LEGACY_TEMP_DIR", "/host/storage/temp"))
DIR_TRABAJO = TEMP_DIR / "cierre_adjudicadas"
LOG_PANEL = TEMP_DIR / "cierre_adjudicadas.log"
PID_FILE = TEMP_DIR / ".cierre-adjudicadas.pid"
MESES_REVISION = int(os.getenv("ADJ_MESES_REVISION", "6"))
TOPE_REZAGADAS_MIN = float(os.getenv("ADJ_TOPE_REZAGADAS_MIN", "120"))

# Tokens que el panel reconoce como fin del proceso.
TOK_FIN = "CIERRE ADJUDICADAS TERMINADO"
TOK_ERROR = "ERROR CRITICO"

_logs: list = []
_lineas: list[str] = []   # para el correo de resumen
_candado = None           # conexión que retiene GET_LOCK durante toda la corrida


def log(msg: str = "") -> None:
    linea = f"[{datetime.now(v.ZONA):%Y-%m-%d %H:%M:%S}] {msg}"
    _lineas.append(linea)
    # Lanzado desde el panel, stdout ya va al mismo log: no duplicar.
    if not os.getenv("CIERRE_SIN_STDOUT"):
        print(linea, flush=True)
    for fh in _logs:
        try:
            fh.write(linea + "\n")
            fh.flush()
        except OSError:
            pass


def _otro_proceso_vivo() -> int | None:
    try:
        pid = int(PID_FILE.read_text().strip())
    except (OSError, ValueError):
        return None
    if pid in (os.getpid(), os.getppid()):
        return None
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        return None


def mantener_vivas(*conexiones) -> None:
    """Reconecta si hace falta. El clásico tiene wait_timeout=1800: la
    verificación contra la API tarda más de 30 min sin tocar la BD y la
    conexión se caía (medido 2026-09-17: 2013 Lost connection a los 87 min)."""
    global _candado
    for cn in conexiones:
        cn.ping(reconnect=True)
    if _candado is not None:
        antes = _candado.thread_id()
        _candado.ping(reconnect=True)
        if _candado.thread_id() != antes:
            if bd.uno(_candado, "SELECT GET_LOCK('cierre_adjudicadas_completo', 0)")[0] != 1:
                raise RuntimeError("se perdió el candado MySQL y otro cierre lo tomó")
            log("   candado MySQL recuperado tras reconectar")


def _sello(mes: str) -> Path:
    return TEMP_DIR / f".cierre_adjudicadas_{mes.replace('-', '')}.done"


def _guardar_reporte(mes: str, modo: str, resultados: list, acciones: list, inicio: str) -> None:
    d = DIR_TRABAJO / "reportes"
    d.mkdir(parents=True, exist_ok=True)
    datos = {
        "mes": mes, "modo": modo, "inicio": inicio, "fin": v.ahora(),
        "estado": v.resumen_estados(resultados),
        "resultados": [r.dict() for r in resultados],
        "acciones": acciones,
    }
    (d / f"mes_{mes}.json").write_text(json.dumps(datos, ensure_ascii=False, indent=1, default=str))


def validar_mes(C, P, O, m: str, mes_cerrado: bool, api_mes: dict | None = None,
                v4: v.Resultado | None = None) -> tuple[list, dict]:
    """Corre las validaciones de un mes. Devuelve (resultados, esperado_consultas)."""
    res = [v.v1_dias_descargados(C, m)]
    res.append(v.v2_listado_vs_api(C, m, api_mes))
    res.append(v.v3_actas(C, m))
    res.append(v4 or v.Resultado("V4", "Actas completas (ítems adjudicados API == BD)",
                                 resumen="sin consultar la API (usar 'validar con API')"))
    res.append(v.v5_prime_licitaciones(C, P, m))
    res.append(v.v6_resumen(C, P, m, mes_cerrado))
    esp = v.esperado_consultas(C, m)
    res.append(v.v7_oc(O, m, esp))
    res.append(v.v8_prime_consulta5(P, m, esp))
    res.append(v.v9_fecha(P, m))
    for r in res:
        icono = {"ok": "OK   ", "falla": "FALLA", "aviso": "AVISO", "omitida": "  -  "}[r.estado]
        log(f"   [{icono}] {r.id} {r.titulo}: {r.resumen}")
    return res, esp


def csv_cenabast(C, mes: str) -> tuple[bytes, int]:
    """CSV de lo adjudicado al comprador CENABAST en el mes (segundo correo del cierre).

    Separador `;` y BOM UTF-8: Excel lo abre en columnas sin importar nada, igual
    que el export "CSV para MS Excel" de phpMyAdmin."""
    ini, fin = bd.rango_mes(mes)
    with C.cursor() as cur:
        cur.execute(f"SELECT * FROM {bd.DB_ADJ}.Licitaciones WHERE RUT = %s AND FECHASQL BETWEEN %s AND %s",
                    (reglas.RUT_CENABAST, ini, fin))
        columnas = [d[0] for d in cur.description]
        filas = cur.fetchall()
    buffer = io.StringIO()
    w = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    w.writerow(columnas)
    for fila in filas:
        w.writerow(["" if v is None else v for v in fila])
    return buffer.getvalue().encode("utf-8-sig"), len(filas)


def universo_v4(C, mes: str, esp: dict) -> list[str]:
    """Licitaciones de `mes` que se verifican contra la API: las que entran a
    consulta5 (las que venden los reportes) y las marcadas sin filas."""
    i_adq = bd.COLS_LICITACIONES.index("ADQUISICION")
    estado = v.estado_actas(C, mes)
    return sorted({f[i_adq] for f in esp["c3"]} | set(estado["marcadas_sin_filas"]))


def publicar_mes(C, P, O, m: str, es_el_mes: bool, acciones: list) -> None:
    """Paso 4 para un mes: Licitaciones a prime, resumen, OC y consulta5."""
    n = pasos.sincronizar_prime(C, P, m, log)
    if n:
        acciones.append({"paso": "prime Licitaciones", "mes": m, "filas": n})
    if es_el_mes:
        pasos.escribir_resumen(C, P, m, [t for t, *_ in reglas.TABLAS_RESUMEN], DIR_TRABAJO / "respaldos", log)
        acciones.append({"paso": "resumen 6 tablas", "mes": m})
    else:
        r6 = v.v6_resumen(C, P, m, mes_cerrado=False)
        recalc, copiar = [], []
        for t, _c, _s, foto in reglas.TABLAS_RESUMEN:
            comp = r6.detalle["tablas"][t]
            if not foto and not comp["clasico"]["iguales"]:
                recalc.append(t)
            elif not comp["prime"]["iguales"]:
                copiar.append(t)
        if recalc:
            pasos.escribir_resumen(C, P, m, recalc, DIR_TRABAJO / "respaldos", log)
            acciones.append({"paso": "resumen recalculado", "mes": m, "tablas": recalc})
        if copiar:
            pasos.copiar_resumen_a_prime(C, P, m, copiar, DIR_TRABAJO / "respaldos", log)
            acciones.append({"paso": "resumen copiado a prime", "mes": m, "tablas": copiar})
    esp = v.esperado_consultas(C, m)
    if es_el_mes or v.v7_oc(O, m, esp).estado != "ok" or v.v8_prime_consulta5(P, m, esp).estado != "ok":
        # El clásico cambia mientras corre el cierre (el proceso diario baja actas
        # con FECHASQL del mes y se clasifica en el panel): si no calza, se
        # recalcula la regla y se repite una vez antes de dar el mes por fallado.
        for intento in (1, 2):
            try:
                pasos.recalcular_oc(C, O, m, esp, log)
                break
            except pasos.NoCalza as exc:
                if intento == 2:
                    raise
                log(f"   {exc}")
                log("   se recalcula la regla desde el clásico y se repite el OC una vez")
                mantener_vivas(C, P, O)
                esp = v.esperado_consultas(C, m)
        pasos.publicar_consulta5(O, P, m, esp, log)
        acciones.append({"paso": "OC consulta1/3/5 + prime consulta5", "mes": m, "filas": len(esp["c5"])})
    else:
        log(f"   OC y prime consulta5 {m}: ya calzan con la regla")
    pasos.asegurar_fecha(P, m, log)


def correr(a) -> int:
    mes = a.mes
    meses = bd.meses_hacia_atras(mes, 1 if a.solo_mes else MESES_REVISION)
    ini_mes, fin_mes = bd.rango_mes(mes)
    cache = DIR_TRABAJO / "cache"
    inicio = v.ahora()
    log("=" * 78)
    log(f"CIERRE ADJUDICADAS COMPLETO · modo={a.modo} · mes={mes} · revisión {meses[-1]} → {meses[0]}")
    log("=" * 78)

    if a.modo == "cierre" and _sello(mes).exists() and not a.forzar:
        log(f"El mes {mes} ya está cerrado ({_sello(mes).read_text().strip()}). Usar --forzar para repetir.")
        return 0

    try:
        C, P, O = bd.clasico(), bd.prime(), bd.oc()
    except Exception as exc:  # noqa: BLE001
        log(f"{TOK_ERROR}: sin conexión a MySQL ({exc})")
        return 2
    log("Conexiones OK: clásico, prime y OC")

    # Candado en MySQL (clásico): vale entre contenedores y servidores, a
    # diferencia del PID (el cron corre en un contenedor aparte del panel).
    global _candado
    _candado = bd.clasico()
    if bd.uno(_candado, "SELECT GET_LOCK('cierre_adjudicadas_completo', 0)")[0] != 1:
        log(f"Ya hay otro cierre de adjudicadas corriendo (candado MySQL tomado); no se lanza otro. {TOK_FIN}")
        return 0

    acciones: list = []
    api_mes = None
    v4_mes = None

    if a.modo in ("validar-api", "cierre"):
        log(f"-- Listado de {mes} en la API de Mercado Público")
        api_mes = v.api_listado_mes(mes, cache / f"api_listado_{mes}.json", log)

    if a.modo == "cierre":
        # 1-2. listado y actas
        nuevas = pasos.listado_desde_api(C, api_mes, log)
        acciones.append({"paso": "listado desde API", "mes": mes, "nuevas": nuevas})
        pasos.reconciliar_marcas(C, bd.rango_mes(meses[-1])[0], fin_mes, log)
        pend = pasos.pendientes_actas(C, ini_mes, fin_mes)
        log(f"-- Actas pendientes de {mes}: {len(pend)}")
        acciones.append({"paso": "actas del mes", "mes": mes, **pasos.descargar_actas(C, pend, None, log)})
        if not a.sin_rezagadas and len(meses) > 1:
            dia_antes = (date.fromisoformat(ini_mes) - timedelta(days=1)).isoformat()
            rez = pasos.pendientes_actas(C, bd.rango_mes(meses[-1])[0], dia_antes)
            log(f"-- Actas rezagadas {meses[-1]} → {dia_antes}: {len(rez)} (tope {TOPE_REZAGADAS_MIN:.0f} min)")
            acciones.append({"paso": "actas rezagadas", **pasos.descargar_actas(C, rez, TOPE_REZAGADAS_MIN, log)})

    if a.modo in ("validar-api", "cierre") and not a.sin_verificar_actas:
        # 3. actas del mes contra la API
        esp_mes = v.esperado_consultas(C, mes)
        codigos = universo_v4(C, mes, esp_mes)
        log(f"-- Verificación de actas de {mes} contra la API ({len(codigos)} licitaciones)")
        latido = lambda: mantener_vivas(C, P, O)  # noqa: E731
        v4_mes = v.v4_actas_vs_api(C, codigos, cache / f"api_actas_ok_{mes}.json", log, latido=latido)
        mantener_vivas(C, P, O)
        if a.modo == "cierre" and v4_mes.detalle.get("incompletas"):
            redescargar = [(x["codigo"], x.get("fecha_adjudicacion") or ini_mes) for x in v4_mes.detalle["incompletas"]]
            log(f"   {len(redescargar)} actas no calzan con la API: se vuelven a bajar")
            acciones.append({"paso": "actas incompletas", **pasos.descargar_actas(C, redescargar, None, log)})
            v4_mes = v.v4_actas_vs_api(C, codigos, cache / f"api_actas_ok_{mes}.json", log, latido=latido)
            mantener_vivas(C, P, O)
        log(f"   [{v4_mes.estado.upper():5}] V4 {v4_mes.resumen}")

    if a.modo == "cierre":
        # 4. publicación por mes (el mes cerrado primero). Un mes que falla no
        # detiene a los demás: la validación final lo deja en falla y la corrida
        # del día siguiente lo vuelve a intentar.
        for m in meses:
            mantener_vivas(C, P, O)
            log(f"-- Publicación {m}")
            try:
                publicar_mes(C, P, O, m, m == mes, acciones)
            except Exception as exc:  # noqa: BLE001
                log(f"   ERROR en la publicación de {m}: {type(exc).__name__}: {exc}")
                acciones.append({"paso": "ERROR", "mes": m, "error": f"{type(exc).__name__}: {exc}"[:1000]})
                for cn in (C, P, O):
                    try:
                        cn.rollback()
                    except Exception:  # noqa: BLE001
                        pass

    # 5. validación final
    estado_mes = "ok"
    por_mes: dict = {}
    for m in meses:
        mantener_vivas(C, P, O)
        log(f"-- Validación {m}")
        res, _ = validar_mes(C, P, O, m, mes_cerrado=(m == mes and a.modo == "cierre"),
                             api_mes=api_mes if m == mes else None, v4=v4_mes if m == mes else None)
        _guardar_reporte(m, a.modo, res, [x for x in acciones if x.get("mes") in (m, None)], inicio)
        por_mes[m] = res
        if m == mes:
            estado_mes = v.resumen_estados(res)
    # El CSV de CENABAST se arma antes de cerrar las conexiones (segundo correo).
    cenabast = None
    if a.modo == "cierre" and estado_mes != "falla":
        try:
            cenabast = csv_cenabast(C, mes)
        except Exception as exc:  # noqa: BLE001
            log(f"AVISO: no se pudo armar el CSV de CENABAST ({exc}); el cierre sigue siendo válido.")
    for cn in (C, P, O):
        try:
            cn.close()
        except Exception:  # noqa: BLE001
            pass

    if a.modo == "cierre" and estado_mes != "falla":
        _sello(mes).write_text(f"cerrado {v.ahora()} · estado {estado_mes}")
        log(f"Mes {mes} CERRADO ({estado_mes}). Sello escrito.")
    if a.modo == "cierre":
        if estado_mes != "falla":
            # Aviso a gerencia, una sola vez por mes y solo para el mes recién cerrado
            # (reparar un mes antiguo o el repaso del día 15 no lo repiten).
            if mes == bd.mes_anterior(datetime.now(v.ZONA).date()):
                anio, num = (int(x) for x in mes.split("-"))
                correos.aviso_cierre_adjudicadas(anio, num, log)
                if cenabast:
                    correos.aviso_cenabast_csv(anio, num, cenabast[0], cenabast[1], log)
        if estado_mes != "ok":
            # Resumen técnico también con aviso: un aviso del mes cerrado (p. ej. un
            # acta que el portal no genera) necesita que alguien lo mire.
            resumen_acciones = [{k: (len(val) if isinstance(val, list) and k in ("nuevas", "incompletas") else val)
                                 for k, val in x.items()} for x in acciones]
            correo.enviar(f"Cierre Adjudicadas {mes}: {estado_mes.upper()}",
                          correo.cuerpo_html(mes, estado_mes, por_mes, resumen_acciones, _lineas), log)
    log(f"{TOK_FIN} · mes {mes} · estado {estado_mes.upper()}")
    return 1 if estado_mes == "falla" else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Cierre Adjudicadas completo")
    ap.add_argument("--modo", choices=("validar", "validar-api", "cierre"), default="validar")
    ap.add_argument("--mes", metavar="YYYY-MM", default=None, help="mes a cerrar (por defecto el anterior)")
    ap.add_argument("--forzar", action="store_true", help="repite el cierre aunque exista el sello")
    ap.add_argument("--solo-mes", action="store_true", help="no revisa ni repara meses anteriores")
    ap.add_argument("--sin-rezagadas", action="store_true", help="no baja actas pendientes de meses anteriores")
    ap.add_argument("--sin-verificar-actas", action="store_true",
                    help="no compara las actas con la API (V4); útil para repetir un cierre ya verificado")
    a = ap.parse_args()
    a.mes = a.mes or bd.mes_anterior()
    try:
        bd.rango_mes(a.mes)
    except ValueError:
        ap.error("--mes debe ser YYYY-MM")

    DIR_TRABAJO.mkdir(parents=True, exist_ok=True)
    (DIR_TRABAJO / "logs").mkdir(exist_ok=True)
    otro = _otro_proceso_vivo()
    if otro:
        print(f"Ya hay un cierre de adjudicadas corriendo (PID {otro}); no se lanza otro.")
        return 0
    PID_FILE.write_text(str(os.getpid()))
    _logs.append(open(LOG_PANEL, "w", encoding="utf-8"))
    _logs.append(open(DIR_TRABAJO / "logs" / f"{datetime.now():%Y%m%d_%H%M%S}_{a.modo}_{a.mes}.log", "w", encoding="utf-8"))
    t0 = time.monotonic()
    try:
        rc = correr(a)
    except Exception as exc:  # noqa: BLE001
        log(f"{TOK_ERROR}: {type(exc).__name__}: {exc}")
        for linea in traceback.format_exc().splitlines():
            log("   " + linea)
        log(f"{TOK_FIN} · con error")
        rc = 2
        if a.modo == "cierre":
            # Sin este correo la caída del 1-oct-2026 pasó 12 días sin que nadie la viera.
            try:
                correo.enviar(f"Cierre Adjudicadas {a.mes}: ERROR",
                              correo.cuerpo_html(a.mes, "falla", {}, [], _lineas), log)
            except Exception as exc2:  # noqa: BLE001
                log(f"   no se pudo enviar el correo de error: {exc2}")
    finally:
        log(f"Duración: {(time.monotonic() - t0) / 60:.1f} min")
        for fh in _logs:
            fh.close()
        if _candado is not None:
            try:
                _candado.close()  # libera GET_LOCK
            except Exception:  # noqa: BLE001
                pass
        try:
            if PID_FILE.read_text().strip() == str(os.getpid()):
                PID_FILE.unlink()
        except OSError:
            pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
