"""Actas que no abren: qué licitaciones pendientes bloquean el sello y cuáles no.

Una licitación del listado queda pendiente (estado=0, sin filas en Licitaciones)
por tres motivos muy distintos, y solo uno es nuestro:

    bloqueo    el portal rechaza NUESTRA IP (HTTP 403/429). No dice nada de la
               licitación: medido 2026-12-09, las mismas fichas pedidas a la
               vez desde 4 IP pasan por las que no venían pidiendo y dan 403
               por las que sí. No cuenta como intento; se resuelve saliendo por
               proxy (mercadopublico._html).
    sin acta   la ficha abre pero Mercado Público no publica el acta (revocada,
               suspendida, o adjudicada sin acta). No hay nada que bajar.
    portal     la ficha abre y el acta responde 5xx / timeout. Si pasa en varios
               intentos de días distintos, el acta está rota en el portal
               (897096-1-LE126: HTTP 500 en <1 s en portal y API, nov-2026).

Regla (pedido de la dueña, 2026-12-09): un acta que no abre después de varios
intentos reales NO frena el cierre; los 403 no cuentan como intento. Antes el
umbral era "20 intentos" y, a ~1 intento por día, un acta rota listada en la
segunda mitad del mes dejaba el mes sin sello: noviembre 2026 pasó los 7 días
de cron en FALLA por una sola acta de 7.663, con los datos publicados el día 1.

Función pura (`clasificar`): se prueba sin BD y se mide contra el historial de
`errores_procesamiento`.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass

# Intentos reales (sin contar bloqueos) y días distintos para dar un acta por
# "no abre". Días y no solo intentos: tres fallos en el mismo minuto son un
# corte del portal, no un acta rota.
MIN_INTENTOS = int(os.getenv("ADJ_NO_ABRE_INTENTOS", "5"))
MIN_DIAS = int(os.getenv("ADJ_NO_ABRE_DIAS", "3"))
# Más actas "que no abren" que esto en un mes no es un acta rota: es el portal
# caído. Ahí sí se frena el sello (lo normal es 0 a 2 por mes).
TOPE_MES = int(os.getenv("ADJ_NO_ABRE_TOPE", "10"))
# Respaldo para filas sin historial en errores_procesamiento (contador viejo).
INTENTOS_SIN_HISTORIAL = int(os.getenv("ADJ_INTENTOS_NO_DESCARGABLE", "20"))

_BLOQUEO = re.compile(r"HTTP 403|HTTP 429|403 Client Error|429 Client Error|Forbidden|Too Many Requests", re.I)
_SIN_ACTA = re.compile(r"sin acta|no tiene acta|no encontrada \(404\)|404 en el portal", re.I)
_TIPOS_SIN_ACTA = {"SinActa", "LicitacionNoEncontradaError"}


def tipo_de_error(tipo_error: str | None, mensaje: str | None) -> str:
    """'bloqueo' | 'sin_acta' | 'portal' para una fila de errores_procesamiento.

    Reconoce lo que escribe el cierre (ErrorTemporal / SinActa / Bloqueado) y lo
    que escribe el proceso diario del clásico (HTTPError '403 Client Error…',
    LicitacionNoEncontradaError, ErrorTemporalAPI 'Timeout/Error de red…')."""
    tipo, msj = tipo_error or "", mensaje or ""
    if tipo == "Bloqueado" or _BLOQUEO.search(msj):
        return "bloqueo"
    if tipo in _TIPOS_SIN_ACTA or _SIN_ACTA.search(msj):
        return "sin_acta"
    return "portal"


@dataclass
class Diagnostico:
    licitacion: str
    categoria: str          # 'sin_acta' | 'no_abre' | 'pendiente'
    motivo: str
    intentos_reales: int = 0
    dias: int = 0
    bloqueos: int = 0
    primer_intento: str = ""
    ultimo_intento: str = ""
    ultimo_error: str = ""

    def dict(self) -> dict:
        return asdict(self)


def clasificar(licitacion: str, errores: list[tuple], intentos_contador: int = 0) -> Diagnostico:
    """`errores`: [(fecha_error datetime, tipo_error, mensaje_error)] en orden.

    sin_acta   el último intento real dice que no hay acta publicada  -> aviso
    no_abre    >= MIN_INTENTOS intentos reales en >= MIN_DIAS días    -> aviso
    pendiente  todavía no hay evidencia (o solo bloqueos)             -> bloquea
    """
    reales = [e for e in errores if tipo_de_error(e[1], e[2]) != "bloqueo"]
    d = Diagnostico(licitacion, "pendiente", "", bloqueos=len(errores) - len(reales))
    if errores:
        d.primer_intento = f"{errores[0][0]:%Y-%m-%d}"
        d.ultimo_intento = f"{errores[-1][0]:%Y-%m-%d}"
    if not reales:
        if not errores and intentos_contador >= INTENTOS_SIN_HISTORIAL:
            d.categoria, d.intentos_reales = "no_abre", intentos_contador
            d.motivo = f"{intentos_contador} intentos sin detalle del error"
        elif errores:
            d.motivo = f"solo bloqueos de IP ({d.bloqueos}): nunca se pudo intentar de verdad"
        else:
            d.motivo = "aún sin intentos"
        return d
    d.intentos_reales = len(reales)
    d.dias = len({e[0].date() for e in reales})
    ultimo = reales[-1]
    d.ultimo_error = " ".join((ultimo[2] or "").split())[:160]
    if tipo_de_error(ultimo[1], ultimo[2]) == "sin_acta":
        d.categoria, d.motivo = "sin_acta", "Mercado Público no publica el acta"
    elif d.intentos_reales >= MIN_INTENTOS and d.dias >= MIN_DIAS:
        d.categoria = "no_abre"
        d.motivo = f"el acta falla en el portal: {d.intentos_reales} intentos en {d.dias} días"
    else:
        d.motivo = (f"{d.intentos_reales} intento(s) en {d.dias} día(s); se da por no descargable "
                    f"con {MIN_INTENTOS} intentos en {MIN_DIAS} días")
    return d


def errores_de(cn_c, licitaciones: list[str]) -> dict[str, list[tuple]]:
    """licitación -> [(fecha_error, tipo_error, mensaje_error)] en orden."""
    from cierre_adj import bd
    out: dict[str, list[tuple]] = {x: [] for x in licitaciones}
    for trozo in bd.trozos(licitaciones, 500):
        marcas, vals = bd.en_lista(trozo)
        for lic, fecha, tipo, msj in bd.todos(
            cn_c,
            f"""SELECT licitacion, fecha_error, tipo_error, LEFT(mensaje_error, 300)
                FROM {bd.DB_ADJ}.errores_procesamiento
                WHERE licitacion IN ({marcas}) ORDER BY id""", vals):
            if fecha is not None:
                out[lic].append((fecha, tipo, msj))
    return out


def historico(cn_c, desde: str | None = None) -> list[dict]:
    """Todas las licitaciones del listado que siguen sin acta, con su diagnóstico.

    Devuelve [{mes, fecha_listado, **Diagnostico}], el mes más reciente primero.
    Solo lectura.
    Candidatas + IN por índice: un EXISTS contra Licitaciones en el WHERE de
    listado_api hace LooseScan y bloquea la tabla minutos (medido 2026-09-16)."""
    from cierre_adj import bd
    filas = bd.todos(
        cn_c,
        f"""SELECT licitacion, MIN(fecha_descarga), MAX(COALESCE(intentos, 0))
            FROM {bd.DB_ADJ}.listado_api WHERE estado = 0 {"AND fecha_descarga >= %s" if desde else ""}
            GROUP BY licitacion""",
        (desde,) if desde else None)
    con_acta: set[str] = set()
    for trozo in bd.trozos([f[0] for f in filas], 500):
        marcas, vals = bd.en_lista(trozo)
        con_acta |= {x for (x,) in bd.todos(
            cn_c, f"SELECT DISTINCT ADQUISICION FROM {bd.DB_ADJ}.Licitaciones WHERE ADQUISICION IN ({marcas})", vals)}
    pendientes = [f for f in filas if f[0] not in con_acta]
    errores = errores_de(cn_c, [f[0] for f in pendientes])
    out = []
    for lic, fecha, intentos in pendientes:
        d = clasificar(lic, errores[lic], intentos)
        out.append({"mes": f"{fecha:%Y-%m}", "fecha_listado": f"{fecha:%Y-%m-%d}", **d.dict()})
    return mas_reciente_primero(out)


def mas_reciente_primero(filas: list[dict]) -> list[dict]:
    """El mes más reciente arriba y el más antiguo abajo (pedido 2026-12-09);
    dentro de cada mes, por código de licitación."""
    return sorted(sorted(filas, key=lambda x: x["licitacion"]), key=lambda x: x["mes"], reverse=True)
