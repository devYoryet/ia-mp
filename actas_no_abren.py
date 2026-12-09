#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Histórico de actas que no abren en Mercado Público, por mes (solo lectura).

Lista TODAS las licitaciones adjudicadas del listado que siguen sin acta, con el
motivo medido en el historial de intentos (cierre_adj/no_abren.py):

    Mercado Público no publica el acta   la ficha abre y no enlaza acta
    El acta falla en el portal           5xx / timeout en varios días distintos
    Pendiente                            todavía sin evidencia (o solo bloqueos de IP)

Las dos primeras NO frenan el sello del cierre; se informan aquí y en el correo
técnico de cada cierre. Consulta además la ficha actual de cada una (nombre y
estado: una "revocada" explica sola por qué no hay acta).

Uso (en el container del panel):
    python actas_no_abren.py                  # arma el informe y lo envía por correo
    python actas_no_abren.py --sin-correo     # solo lo imprime
    python actas_no_abren.py --desde 2026-06-01 --sin-fichas

Destinatarios: ALERT_EMAIL_RECIPIENTS (los del resumen técnico del cierre) más
gerencia (correos.DESTINOS_ACTAS_NO_ABREN, o CORREO_ACTAS_NO_ABREN_DESTINOS en el
.env). `--para "a@x.cl, b@x.cl"` lo envía solo a esas casillas (reenvío puntual).
No escribe en ninguna base de datos.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sys
import time
from collections import Counter
from datetime import datetime

import correos
from cierre_adj import bd, correo, mercadopublico as mp, no_abren, validaciones as v


def destinos() -> str:
    """Técnicos + gerencia, sin repetir casillas."""
    return correos.unir_destinos(
        ", ".join(correo.DESTINOS),
        os.getenv("CORREO_ACTAS_NO_ABREN_DESTINOS", correos.DESTINOS_ACTAS_NO_ABREN))


def _con_fichas(filas: list[dict], pausa: float, log=print, espera_segunda_vuelta: float = 120) -> None:
    """Agrega nombre y estado actual de la ficha. Si el portal rechaza la IP,
    mercadopublico sale por proxy (o espera e insiste); las que igual no se
    lean se reintentan una vez al final y, si no, quedan sin ese dato."""
    sesion = mp.nueva_sesion()

    def leer(f: dict) -> bool:
        try:
            datos = mp.ficha(f["licitacion"], sesion)
        except mp.SinActa:
            f["nombre"], f["estado_mp"] = "", "la ficha no existe (404)"
            return True
        except Exception as exc:  # noqa: BLE001  el informe sale igual
            f["nombre"], f["estado_mp"] = "", "no se pudo consultar la ficha"
            f["_error_ficha"] = type(exc).__name__
            return False
        f["nombre"], f["estado_mp"] = datos["nombre"], datos["estado"]
        f.pop("_error_ficha", None)
        if f["categoria"] == "sin_acta" and datos["enlaza_acta"]:
            f["estado_mp"] += " (la ficha ya enlaza un acta: se bajará en el próximo cierre)"
        return True

    sin_leer = []
    for i, f in enumerate(filas, 1):
        if not leer(f):
            sin_leer.append(f)
        if i % 10 == 0:
            log(f"   fichas: {i}/{len(filas)} ({len(sin_leer)} sin leer)")
        time.sleep(pausa)
    if sin_leer:
        log(f"   fichas: {len(sin_leer)} sin leer; segundo intento en {espera_segunda_vuelta:.0f} s")
        time.sleep(espera_segunda_vuelta)
        quedan = 0
        for f in sin_leer:
            quedan += not leer(f)
            time.sleep(pausa)
        log(f"   fichas: tras el segundo intento quedan {quedan} sin leer")


def _csv(filas: list[dict]) -> bytes:
    columnas = ("mes", "licitacion", "situacion", "intentos_reales", "dias", "bloqueos", "primer_intento",
                "ultimo_intento", "fecha_listado", "estado_mp", "nombre", "ultimo_error", "motivo")
    salida = io.StringIO()
    w = csv.writer(salida, delimiter=";", lineterminator="\r\n")
    w.writerow(columnas)
    for f in filas:
        fila = {**f, "situacion": correo.SITUACION.get(f["categoria"], f["categoria"])}
        w.writerow([fila.get(c, "") for c in columnas])
    return salida.getvalue().encode("utf-8-sig")   # BOM: Excel lo abre en columnas


def _html(filas: list[dict], hoy: str) -> str:
    por_mes: dict[str, Counter] = {}
    for f in filas:
        por_mes.setdefault(f["mes"], Counter())[f["categoria"]] += 1
    td = "padding:3px 10px;border:1px solid #ccc"
    resumen = ("<table style='border-collapse:collapse;font-size:13px'><tr>"
               + "".join(f"<th style='{td};background:#f0f0f0'>{t}</th>" for t in
                         ("Mes", "MP no publica el acta", "El acta falla en el portal", "Pendiente", "Total")) + "</tr>")
    for m in sorted(por_mes, reverse=True):   # el mes más reciente arriba
        c = por_mes[m]
        resumen += (f"<tr><td style='{td}'><b>{m}</b></td><td style='{td};text-align:right'>{c['sin_acta'] or ''}</td>"
                    f"<td style='{td};text-align:right'>{c['no_abre'] or ''}</td>"
                    f"<td style='{td};text-align:right'>{c['pendiente'] or ''}</td>"
                    f"<td style='{td};text-align:right'><b>{sum(c.values())}</b></td></tr>")
    tot = Counter(f["categoria"] for f in filas)
    resumen += (f"<tr><td style='{td}'><b>Total</b></td><td style='{td};text-align:right'><b>{tot['sin_acta']}</b></td>"
                f"<td style='{td};text-align:right'><b>{tot['no_abre']}</b></td>"
                f"<td style='{td};text-align:right'><b>{tot['pendiente']}</b></td>"
                f"<td style='{td};text-align:right'><b>{len(filas)}</b></td></tr></table>")
    return (
        "<div style='font-family:Arial,sans-serif;font-size:14px'>"
        f"<h2>Actas que no abren en Mercado Público — histórico por mes (al {hoy})</h2>"
        f"<p>Licitaciones adjudicadas del listado que siguen sin acta descargada: <b>{len(filas)}</b>. "
        "El mes es el del listado de adjudicación.</p>"
        "<ul><li><b>Mercado Público no publica el acta</b>: la ficha abre, pero no enlaza un acta "
        "(revocada, suspendida o adjudicada sin acta). No hay nada que descargar.</li>"
        "<li><b>El acta falla en el portal</b>: la ficha enlaza el acta, pero el portal responde con error "
        f"en al menos {no_abren.MIN_INTENTOS} intentos reales de {no_abren.MIN_DIAS} días distintos.</li>"
        "<li><b>Pendiente</b>: todavía sin evidencia suficiente; es la única situación que frena el sello.</li></ul>"
        "<p>Los bloqueos de IP del portal (403/429) no cuentan como intento: se resuelven saliendo por proxy. "
        "Todas se siguen reintentando en cada cierre mientras estén dentro de los meses revisados; "
        "si un acta aparece, se descarga y el mes se repara solo.</p>"
        f"<h3>Resumen por mes</h3>{resumen}"
        f"<h3>Detalle</h3>{correo.tabla_no_abren(filas)}"
        "<p style='color:#777;font-size:12px'>Se adjunta el detalle en CSV. "
        "Generado por actas_no_abren.py (ia-mp).</p></div>")


def main() -> int:
    ap = argparse.ArgumentParser(description="Histórico de actas que no abren, por mes")
    ap.add_argument("--desde", metavar="YYYY-MM-DD", default=None, help="solo listadas desde esta fecha")
    ap.add_argument("--sin-fichas", action="store_true", help="no consulta la ficha actual de cada licitación")
    ap.add_argument("--sin-correo", action="store_true", help="solo imprime")
    ap.add_argument("--pausa", type=float, default=2.0, help="segundos entre fichas")
    ap.add_argument("--para", metavar="CASILLAS", default=None,
                    help="enviar solo a estas casillas (por defecto: técnicos + gerencia)")
    a = ap.parse_args()

    def log(msg: str = "") -> None:
        print(f"[{datetime.now(v.ZONA):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)

    C = bd.clasico()
    filas = no_abren.historico(C, a.desde)
    C.close()
    log(f"Licitaciones del listado sin acta: {len(filas)}")
    if not a.sin_fichas:
        _con_fichas(filas, a.pausa, log)
        if mp.uso_proxy["bloqueos"]:
            log(f"   portal: IP bloqueada {mp.uso_proxy['bloqueos']} vez/veces; "
                f"{mp.uso_proxy['paginas_por_proxy']} fichas leídas por proxy")
    for f in filas:
        log(f"   {f['mes']} {f['licitacion']:<18} {correo.SITUACION.get(f['categoria'], f['categoria']):<36} "
            f"{f['intentos_reales']:>3} intentos / {f['dias']:>2} días / {f['bloqueos']:>2} bloqueos · "
            f"{f.get('estado_mp', '')} · {f.get('nombre', '')[:60]}")
    tot = Counter(f["categoria"] for f in filas)
    log(f"Total {len(filas)}: MP no publica el acta {tot['sin_acta']} · el acta falla en el portal {tot['no_abre']} · "
        f"pendientes {tot['pendiente']}")
    if a.sin_correo:
        return 0
    hoy = f"{datetime.now(v.ZONA):%d-%m-%Y}"
    cuerpo = _html(filas, hoy)
    texto = (f"Actas que no abren en Mercado Público, histórico por mes (al {hoy}).\n\n"
             f"Total {len(filas)}: Mercado Público no publica el acta {tot['sin_acta']}; el acta falla en el portal "
             f"{tot['no_abre']}; pendientes {tot['pendiente']}.\n\nEl detalle va en el CSV adjunto.")
    ok = correos.enviar(f"Actas que no abren en Mercado Público - histórico por mes (al {hoy})", texto,
                        a.para or destinos(), log,
                        adjuntos=[(f"actas_que_no_abren_{datetime.now(v.ZONA):%Y%m%d}.csv", _csv(filas), "csv")],
                        html=cuerpo)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
