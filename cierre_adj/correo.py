"""Resumen técnico del cierre (solo cuando falla). Se envía con correos.enviar:
mismo remitente y prefijo "[Automático]" que los avisos de negocio."""

from __future__ import annotations

import html
import os
import re

from cierre_adj import no_abren

DESTINOS = [x.strip() for x in os.getenv(
    "ALERT_EMAIL_RECIPIENTS", "soporte.ti@pharmatender.cl,y.danoun@pharmatender.cl").split(",") if x.strip()]
COLOR = {"ok": "#1e7e34", "aviso": "#b8860b", "falla": "#c82333", "omitida": "#777"}


SITUACION = {"sin_acta": "Mercado Público no publica el acta", "no_abre": "El acta falla en el portal",
             "pendiente": "Pendiente (aún bloquea el sello)"}
_TD = "padding:3px 8px;border:1px solid #ccc"


def tabla_no_abren(filas: list[dict]) -> str:
    """Tabla HTML de actas que no abren, por mes. `filas`: dicts con mes,
    licitacion, categoria y, si se conocen, intentos_reales, dias, bloqueos,
    primer_intento, ultimo_intento, estado_mp, nombre, ultimo_error."""
    if not filas:
        return "<p>Ninguna: todas las licitaciones del listado tienen su acta.</p>"
    titulos = ("Mes", "Licitación", "Situación", "Intentos reales", "Días distintos", "Bloqueos de IP (no cuentan)",
               "Primer intento", "Último intento", "Estado en MP", "Nombre", "Último error")
    out = ("<table style='border-collapse:collapse;font-size:12px'><tr>"
           + "".join(f"<th style='{_TD};background:#f0f0f0;text-align:left'>{t}</th>" for t in titulos) + "</tr>")
    anterior = None
    for f in no_abren.mas_reciente_primero(filas):
        lic = html.escape(f["licitacion"])
        enlace = (f"<a href='https://www.mercadopublico.cl/Procurement/Modules/RFB/DetailsAcquisition.aspx"
                  f"?idlicitacion={lic}'>{lic}</a>")
        celdas = (f"<b>{f['mes']}</b>" if f["mes"] != anterior else "", enlace,
                  SITUACION.get(f["categoria"], f["categoria"]), f.get("intentos_reales", ""), f.get("dias", ""),
                  f.get("bloqueos", ""), f.get("primer_intento", ""), f.get("ultimo_intento", ""),
                  html.escape(str(f.get("estado_mp", ""))), html.escape(str(f.get("nombre", ""))[:110]),
                  html.escape(str(f.get("ultimo_error", ""))[:90]))
        color = COLOR["falla"] if f["categoria"] == "pendiente" else "#222"
        out += "<tr>" + "".join(f"<td style='{_TD};color:{color}'>{c}</td>" for c in celdas) + "</tr>"
        anterior = f["mes"]
    return out + "</table>"


def _no_abren_de_validacion(meses: dict) -> list[dict]:
    """Filas para tabla_no_abren desde el detalle de V3 de cada mes revisado."""
    filas = []
    for m, resultados in meses.items():
        for r in resultados:
            if r.id != "V3":
                continue
            d = r.detalle or {}
            filas += [{"mes": m, "licitacion": x, "categoria": "sin_acta"} for x in d.get("sin_acta_en_mp", [])]
            filas += [{"mes": m, "licitacion": x["licitacion"], "categoria": "no_abre",
                       "intentos_reales": x.get("intentos", ""), "dias": x.get("dias", ""),
                       "bloqueos": x.get("bloqueos", ""), "ultimo_error": x.get("ultimo_error", "")}
                      for x in d.get("no_descargables", [])]
            filas += [{"mes": m, "licitacion": x, "categoria": "pendiente",
                       "ultimo_error": (d.get("motivo_pendientes") or {}).get(x, "")} for x in d.get("pendientes", [])]
    return filas


def cuerpo_html(mes: str, estado: str, meses: dict, acciones: list, lineas_log: list[str]) -> str:
    filas = ""
    for m, resultados in meses.items():
        celdas = "".join(
            f"<td style='padding:3px 8px;color:{COLOR.get(r.estado, '#777')}' title='{html.escape(r.resumen)}'>"
            f"{r.id} {r.estado}</td>" for r in resultados)
        filas += f"<tr><td style='padding:3px 8px'><b>{m}</b></td>{celdas}</tr>"
    acc = "".join(f"<li>{html.escape(str(a))}</li>" for a in acciones) or "<li>sin cambios</li>"
    detalle = "".join(
        f"<li><b>{m} {r.id}</b> {html.escape(r.titulo)}: {html.escape(r.resumen)}</li>"
        for m, resultados in meses.items() for r in resultados if r.estado in ("falla", "aviso"))
    return (
        f"<div style='font-family:Arial,sans-serif'>"
        f"<h2 style='color:{COLOR.get(estado, '#555')}'>Cierre Adjudicadas {mes}: {estado.upper()}</h2>"
        f"<table border='1' style='border-collapse:collapse;font-size:12px'>{filas}</table>"
        f"<h3>Fallas y avisos</h3><ul>{detalle or '<li>ninguno</li>'}</ul>"
        f"<h3>Actas que no abren (meses revisados)</h3>{tabla_no_abren(_no_abren_de_validacion(meses))}"
        f"<p style='color:#777;font-size:12px'>Un acta que no abre tras varios intentos reales en días distintos, "
        f"o que Mercado Público no publica, no frena el sello. Los bloqueos de IP (403/429) no cuentan como intento. "
        f"Histórico completo: <code>python actas_no_abren.py</code>.</p>"
        f"<h3>Acciones</h3><ul style='font-size:12px'>{acc}</ul>"
        f"<h3>Log</h3><pre style='font-size:11px;background:#f6f6f6;padding:8px'>"
        f"{html.escape(chr(10).join(lineas_log[-300:]))}</pre>"
        f"<p style='color:#777;font-size:12px'>Panel: https://iabot.pharmatender.cl/legacy/cierre-adjudicadas</p></div>"
    )


def enviar(asunto: str, cuerpo: str, log=print) -> bool:
    """Resumen técnico (solo cuando el cierre falla). Mismo emisor que los avisos de negocio."""
    import correos
    texto = re.sub(r"<[^>]+>", " ", cuerpo)
    return correos.enviar(asunto, html.unescape(texto), ", ".join(DESTINOS), log, html=cuerpo)
