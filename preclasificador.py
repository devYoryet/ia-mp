"""Pre-clasificador local — etapa SIN costo de API.

Las descripciones de mercadopublico.cl son MUY repetitivas: los mismos productos
se licitan una y otra vez. Este módulo memoriza el histórico — si una persona ya
clasificó una descripción idéntica, reutiliza esa etiqueta. Resuelve gratis una
parte grande del volumen y deja a Claude solo lo nuevo o ambiguo.

Usa la conexión compartida del worker (no abre una por fila)."""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Optional

from config import config
from db import conexion_worker
from reglas import normalizar, normalizar_valor

log = logging.getLogger("preclasificador")


@dataclass
class Prediccion:
    interes: int
    pactivo: Optional[str]
    composicion: Optional[str]
    presentacion: Optional[str]
    confianza: float
    soporte: int  # cuántas veces se vio esa descripción ya clasificada


# Clasificación humana más frecuente para una descripción IDÉNTICA.
# Excluye la propia fila (clave para que el backtest no haga trampa) y los bots.
_SQL = """
SELECT pactivo, composicion, presentacion, estado_gestor, COUNT(*) AS n
FROM `{tabla}`
WHERE Descripcion = %s
  AND id <> %s
  AND estado_gestor IS NOT NULL
  AND nombre_clasificador IS NOT NULL
  AND nombre_clasificador NOT REGEXP '^(Bot|BOT|IA_)'
GROUP BY pactivo, composicion, presentacion, estado_gestor
ORDER BY n DESC
LIMIT 1
"""


def buscar_en_historico(
    tabla: str, descripcion: Optional[str], fila_id: int
) -> Optional[Prediccion]:
    """Devuelve la etiqueta humana de una descripción idéntica ya clasificada,
    o None si no hay precedente."""
    if not descripcion or len(descripcion.strip()) < 8:
        return None
    conn = conexion_worker()
    with conn.cursor() as cur:
        cur.execute(_SQL.format(tabla=tabla), (descripcion, fila_id))
        r = cur.fetchone()
    if not r or not r.get("n"):
        return None
    soporte = int(r["n"])
    interes = int(r["estado_gestor"])
    # Asimetría descarte vs interés: un DESCARTE del histórico con soporte bajo
    # NO es confiable — puede ser un error humano puntual reproducido (backtest
    # 2026-05-22: 9 falsos negativos así, todos con soporte 1-2; ej. una fila
    # "ERITROPOYETINA" descartada por error). Si no alcanza el umbral, se
    # devuelve None y la fila sigue a cruce Base / reglas / Claude — que tienen
    # otra oportunidad de reconocerla. El interés sí se devuelve con soporte 1:
    # un falso positivo lo filtra el panel humano; un falso negativo, no.
    if interes == 0 and soporte < config.umbral_descarte_historico:
        return None
    confianza = min(0.99, 0.85 + 0.02 * soporte)
    return Prediccion(
        interes=interes,
        pactivo=r.get("pactivo"),
        composicion=r.get("composicion"),
        presentacion=r.get("presentacion"),
        confianza=confianza,
        soporte=soporte,
    )


# --- composición/presentación dominantes de un pactivo en el histórico --------
# COMODÍN "no se pudo inferir" — forma que usan los humanos. Distinto del valor
# del catálogo "Sin Clas" (con s) que sí es composición real para Polivitamínico,
# Oligoelementos, etc. y se asigna a través de comp_index/pres_index.
SIN_CLA = "Sin cla"

# Cache en memoria: {tabla: {pactivo_normalizado: (comp_dominante, pres_dominante)}}.
# Se llena UNA vez al arrancar el worker con un solo GROUP BY por tabla. Así la
# Etapa 2 (reglas) NO dispara un full-table-scan de compra_agil por cada fila
# que matchea un pactivo — que es lo único de la cascada que estresaba la BD.
_COMP_PRES: dict[str, dict[str, tuple]] = {}

# Cache paralelo con TODAS las opciones (no solo la dominante). Permite, dada una
# descripción y un pactivo, elegir la (comp, pres) que efectivamente EXISTE para
# ese fármaco y que mejor encaja con el texto — en vez de aceptar generación
# libre. Estructura: {tabla: {pactivo_norm: [(comp, pres, n_veces), ...]}}.
_COMP_PRES_OPCIONES: dict[str, dict[str, list[tuple]]] = {}

# Una sola pasada por tabla: comp/pres de TODOS los pactivos de interés.
_SQL_CP_TODOS = """
SELECT pactivo, composicion, presentacion, COUNT(*) AS n
FROM `{tabla}`
WHERE estado_gestor = 1 AND pactivo IS NOT NULL AND pactivo <> ''
  AND nombre_clasificador IS NOT NULL
  AND nombre_clasificador NOT REGEXP '^(Bot|BOT|IA_)'
GROUP BY pactivo, composicion, presentacion
"""

# Fallback: comp/pres de UN pactivo (solo si no se precargó — p. ej. un script
# suelto). El worker siempre precarga, así que nunca llega acá.
_SQL_CP_UNO = """
SELECT composicion, presentacion, COUNT(*) AS n
FROM `{tabla}`
WHERE pactivo = %s AND estado_gestor = 1
  AND nombre_clasificador IS NOT NULL
  AND nombre_clasificador NOT REGEXP '^(Bot|BOT|IA_)'
GROUP BY composicion, presentacion
"""


def _dominante(pares: list, total: int, umbral: float = 0.5, soporte_min: int = 3) -> str:
    """Valor dominante de una distribución, o 'Sin Cla' si ninguno domina."""
    acc: "Counter[str]" = Counter()
    for valor, n in pares:
        v = (valor or "").strip()
        if v:
            acc[v] += n
    if not acc:
        return SIN_CLA
    valor, n = acc.most_common(1)[0]
    return valor if (total >= soporte_min and n / total >= umbral) else SIN_CLA


def _resolver(filas: list) -> tuple:
    """De una lista de (composicion, presentacion, n) saca el par dominante."""
    total = sum(int(n) for _, _, n in filas)
    comp = _dominante([(c, int(n)) for c, _, n in filas], total)
    pres = _dominante([(p, int(n)) for _, p, n in filas], total)
    return (comp, pres)


def precargar_comp_pres(tablas) -> None:
    """Precalcula en memoria la composición/presentación dominante de CADA
    pactivo, con un único GROUP BY por tabla. Llamar UNA vez al arrancar el
    worker — reemplaza el scan por fila de la Etapa 2."""
    conn = conexion_worker()
    for tabla in tablas:
        por_pactivo: "dict[str, list]" = defaultdict(list)
        with conn.cursor() as cur:
            cur.execute(_SQL_CP_TODOS.format(tabla=tabla))
            for f in cur.fetchall():
                por_pactivo[normalizar(f["pactivo"])].append(
                    (f["composicion"], f["presentacion"], int(f["n"]))
                )
        _COMP_PRES[tabla] = {p: _resolver(fs) for p, fs in por_pactivo.items()}
        # Lista cruda de opciones por pactivo (orden estable: más frecuente primero).
        _COMP_PRES_OPCIONES[tabla] = {
            p: sorted(fs, key=lambda x: -x[2]) for p, fs in por_pactivo.items()
        }
        log.info("comp/pres precalculado en memoria: %s -> %d pactivos",
                 tabla, len(_COMP_PRES[tabla]))


def elegir_comp_pres_por_descripcion(
    tabla: str, pactivo: Optional[str], descripcion: Optional[str]
) -> tuple:
    """Una vez fijado el pactivo, comp/pres ya NO son texto libre — son una de
    las opciones reales que existen para ese fármaco en el histórico humano.
    Esta función mira esa lista finita y devuelve la (comp, pres) que mejor
    calza con la DESCRIPCIÓN actual.

    Score por opción:
      +2 si la composición normalizada (sin espacios) aparece en la descripción
         normalizada (capta '500mg' aunque la glosa diga '500 MG' o '500 mg').
      +1 si la presentación aparece como palabra (admite plural) en la glosa.
    Entre las mejores, gana la más frecuente. Si ninguna marca coincidencia,
    devuelve (None, None) y la cascada cae al respaldo de moda histórica.

    Para Claude resuelve el problema medido: comp/pres se equivocan en >2/3 de
    las filas porque genera texto libre que no existe para ese pactivo.
    """
    if not pactivo or not descripcion:
        return (None, None)
    cache = _COMP_PRES_OPCIONES.get(tabla)
    if not cache:
        return (None, None)
    opciones = cache.get(normalizar(pactivo))
    if not opciones:
        return (None, None)

    desc = normalizar(descripcion)
    if not desc:
        return (None, None)
    desc_sin_esp = desc.replace(" ", "")

    mejor: tuple | None = None
    mejor_score = 0
    for comp, pres, n in opciones:
        score = 0
        cn = normalizar_valor(comp or "")  # comp normalizado sin espacios
        if cn and cn in desc_sin_esp:
            score += 2
        pn = normalizar(pres or "")
        if pn and re.search(rf"\b{re.escape(pn)}s?\b", desc):
            score += 1
        if score == 0:
            continue
        # Mejor score gana; con el mismo score, la opción más frecuente.
        if score > mejor_score or (score == mejor_score and (mejor is None or n > mejor[2])):
            mejor = (comp, pres, n)
            mejor_score = score

    if mejor is None:
        return (None, None)
    return (mejor[0], mejor[1])


def comp_pres_por_pactivo(tabla: str, pactivo: Optional[str]) -> tuple:
    """Composición y presentación más frecuentes de un pactivo en el histórico
    humano. Cada una es su valor dominante, o 'Sin Cla' si no hay uno claro
    (caso en que el comodín «Sin Cla» es justamente la respuesta correcta).

    Lee del cache en memoria si el worker lo precargó; si no, consulta puntual."""
    if not pactivo:
        return (SIN_CLA, SIN_CLA)
    cache = _COMP_PRES.get(tabla)
    if cache is not None:
        return cache.get(normalizar(pactivo), (SIN_CLA, SIN_CLA))
    # Fallback sin precarga — solo scripts sueltos; el worker nunca cae acá.
    conn = conexion_worker()
    with conn.cursor() as cur:
        cur.execute(_SQL_CP_UNO.format(tabla=tabla), (pactivo,))
        filas = cur.fetchall()
    if not filas:
        return (SIN_CLA, SIN_CLA)
    return _resolver([(f["composicion"], f["presentacion"], int(f["n"])) for f in filas])


def _unif_decimal(s: str) -> str:
    """Unifica el separador decimal para COMPARAR: '7,5'->'7.5'. La coma chilena
    y el punto son la misma dosis ('7,5mg' == '7.5 mg')."""
    return (s or "").replace(",", ".")


# 'gr'/'grs' = gramos (forma común en glosas). Orden: las más largas primero.
_RE_NUM_UNIT = re.compile(r"^([\d.]+)(mcg|ug|mg|kg|grs|gr|g|ml|cc|lt|l)$")
_A_MG = {"kg": 1e6, "g": 1e3, "gr": 1e3, "grs": 1e3, "mg": 1.0, "mcg": 1e-3, "ug": 1e-3}
_A_ML = {"lt": 1e3, "l": 1e3, "cc": 1.0, "ml": 1.0}


def _fmt_num(x: float) -> str:
    """Número sin notación científica ni ceros sobrantes: 1000.0->'1000', 7.5->'7.5'."""
    return ("%f" % x).rstrip("0").rstrip(".")


def _canon_unidad_simple(v: str) -> str:
    """Canon de UN 'numero+unidad': masa→mg ('1g'->'1000mg', '5000mcg'->'5mg'),
    volumen→ml ('cc'->'ml', '1l'->'1000ml'). No-match (%, mg/ml, sin unidad) → v."""
    m = _RE_NUM_UNIT.match(v or "")
    if not m:
        return v
    try:
        num = float(m.group(1))
    except ValueError:
        return v
    u = m.group(2)
    if u in _A_MG:
        return _fmt_num(num * _A_MG[u]) + "mg"
    if u in _A_ML:
        return _fmt_num(num * _A_ML[u]) + "ml"
    return v


def _canon_unidad(v: str) -> str:
    """Lleva un valor a BASE canónica para matchear equivalencias de unidad.
    - Simple: '1g'=='1000mg', 'cc'=='ml'.
    - COMPUESTO (pactivo de 2-3 principios): cada componente lleva su dosis y
      unidad propia, ej. '800mg-20mg', '0,8g-20mg'. Se separa por '-'/'+' y se
      canoniza CADA parte SOLO si TODAS son numero+unidad ('0.8g-20mg'->'800mg-20mg').
      Si alguna parte no tiene unidad propia ('40-12,5mg' = unidad compartida, o
      rangos '5-10mg'), se deja LITERAL (matchea como está).
    Deja INTACTO %, mg/ml, 'Sin cla' / 'Sin Clas' (esas se short-circuitean antes,
    son comp válidas distintas), vacío. Entra normalizado
    (_unif_decimal(normalizar_valor(...))). Se aplica a AMBOS lados → solo AGREGA
    equivalencias, nunca rompe un literal."""
    if not v:
        return v
    if "-" in v or "+" in v:
        sep = "-" if "-" in v else "+"
        partes = v.split(sep)
        if all(_RE_NUM_UNIT.match(p) for p in partes):
            return sep.join(_canon_unidad_simple(p) for p in partes)
        return v
    return _canon_unidad_simple(v)


def canonizar_comp(tax, tabla: str, pactivo: Optional[str], comp: Optional[str]) -> Optional[str]:
    """VALIDADOR FINAL de composición — confirma que la comp asignada EXISTE para
    el pactivo en el catálogo (Base + diccionario + histórico humano). Resuelve:
      - formato decimal: '7.5 mg' -> '7,5mg' (la forma canónica del catálogo);
      - dosis/volumen inventado: 'Clorhexidina 50ml' (no es comp de Clorhexidina,
        que son '0,2%','2%'...) -> 'Sin cla', porque la IA NO inventa.
    Si el pactivo no tiene comps conocidas (pactivo nuevo sin histórico ni Base),
    deja la comp tal cual — no rompe lo que no puede verificar. NO toca el comodín
    'Sin cla' / valor 'Sin Clas'."""
    if not comp or not comp.strip():
        return comp
    nv = normalizar_valor(comp)
    if nv in ("sincla", "sinclas"):
        return comp
    pact_n = normalizar(pactivo or "")
    if not pact_n:
        return comp
    # {decimal_unificado(normalizado): forma_canónica}. Base/diccionario PRIMERO
    # (forma oficial del catálogo, p.ej. '7,5mg' con coma chilena), luego el
    # histórico humano ordenado por frecuencia — setdefault da prioridad a Base.
    # Clave: decimal unificado + canon de unidad ('1g' y '1000mg' caen al mismo
    # canónico). El valor es la forma REAL del catálogo (Base primero por setdefault).
    mapa: dict = {}
    hay = False
    for c in sorted(getattr(tax, "comp_por_pactivo", {}).get(pact_n, set())):
        if c and c.strip():
            hay = True
            mapa.setdefault(_canon_unidad(_unif_decimal(normalizar_valor(c))), c.strip())
    for c, _p, _n in _COMP_PRES_OPCIONES.get(tabla, {}).get(pact_n, []):
        if c and c.strip():
            hay = True
            mapa.setdefault(_canon_unidad(_unif_decimal(normalizar_valor(c))), c.strip())
    if not hay:
        return comp  # pactivo sin comps conocidas — no validar (no romper)
    return mapa.get(_canon_unidad(_unif_decimal(nv)), "Sin cla")


def canonizar_pres(tax, tabla: str, pactivo: Optional[str], pres: Optional[str]) -> Optional[str]:
    """VALIDADOR FINAL de presentación (análogo a canonizar_comp, sin decimal).
    Confirma que la presentación exista para el pactivo (Base + diccionario +
    histórico humano). Si no existe (p.ej. 'Caja' para un pactivo cuya forma real
    es 'Comprimido') → 'Sin cla'. Pactivo sin presentaciones conocidas → no toca."""
    if not pres or not pres.strip():
        return pres
    nv = normalizar_valor(pres)
    if nv in ("sincla", "sinclas"):
        return pres
    pact_n = normalizar(pactivo or "")
    if not pact_n:
        return pres
    mapa: dict = {}
    hay = False
    for m in sorted(getattr(tax, "pres_por_pactivo", {}).get(pact_n, set())):
        if m and m.strip():
            hay = True
            mapa.setdefault(_canon_unidad(_unif_decimal(normalizar_valor(m))), m.strip())
    for _c, p, _n in _COMP_PRES_OPCIONES.get(tabla, {}).get(pact_n, []):
        if p and p.strip():
            hay = True
            mapa.setdefault(_canon_unidad(_unif_decimal(normalizar_valor(p))), p.strip())
    if not hay:
        return pres
    return mapa.get(_canon_unidad(_unif_decimal(nv)), "Sin cla")


# Tokens de dosis crudos en una glosa (para el fallback de comp comodín).
_RE_DOSIS_GLOSA = re.compile(
    r"(\d[\d.,]*)\s*(mg/ml|mg/g|ui/ml|mcg|ug|mg|kg|grs|gr|g|ui|%|ml|cc|lt|l)\b",
    re.IGNORECASE,
)


def recuperar_comp_de_glosa(tax, tabla: str, pactivo: Optional[str],
                            texto: Optional[str]) -> Optional[str]:
    """Cuando la composición quedó comodín ('Sin cla') — típico del histórico, que
    devuelve la etiqueta humana verbatim — intenta RECUPERARLA de la glosa:
      1) `extraer_de_glosa` (maneja compuestos y la dosis más relevante), y
      2) si no, tokens de dosis crudos (recupera unit-mismatch que extraer rechaza,
         p.ej. '1g' cuando el catálogo guarda '1000mg').
    Cada candidato se VALIDA per-pactivo con `canonizar_comp` (unit-aware): devuelve
    la forma REAL del catálogo o None. NO inventa — solo si esa comp EXISTE para el
    pactivo. No toca el pactivo (solo rellena la comp comodín)."""
    if not texto or not pactivo:
        return None
    cands: list = []
    try:
        cg, _pg = tax.extraer_de_glosa(texto, pactivo)
        if cg:
            cands.append(cg)
    except Exception:  # noqa: BLE001
        pass
    for num, uni in _RE_DOSIS_GLOSA.findall(texto):
        cands.append((num + uni).replace(" ", ""))
    for cand in cands:
        cc = canonizar_comp(tax, tabla, pactivo, cand)
        if cc and normalizar_valor(cc) not in ("sincla", "sinclas"):
            return cc
    return None


# ── Convención del árbol para APÓSITO (auditoría fase 2, 10-dic-2026) ─────────
# PRESENTACIÓN: el árbol oficial (Base ∪ diccionario ∪ pactivos_extra) de
# 'Aposito' admite UNA sola presentación, 'Sin Clas'. Así está en todo el
# histórico previo a la IA (20.751 compras ágiles + 12.007 licitaciones) y en el
# 100 % del desglose que las personas tipean sin sugerencia. 'Aposito' como
# presentación apareció el 29-may-2026 con la IA y se autoalimentaba: la IA la
# sugería, se aprobaba, entraba al histórico humano y `canonizar_pres` la daba
# por válida. Acá se impone la única presentación del árbol oficial (no la del
# histórico). Si algún día Base le agrega otra presentación, esto deja de forzar.
#
# COMPOSICIÓN: el TIPO del árbol cuando la DESCRIPCIÓN nombra exactamente uno
# (si nombra dos — "alginato con plata" — no se elige). Solo rellena una comp
# vacía o sin tipo ('Sin cla' / 'Sin Clas'); nunca cambia un tipo ya puesto.
# Medido sobre 50.762 apósitos aprobados: cuando la persona puso un tipo y la
# glosa nombra uno solo, coinciden en el 95,1 % (8.197 filas); el desacuerdo es
# sobre todo "Aquacel/Mepilex AG" que un revisor etiqueta 'Con Alginato'.
# Palabras descartadas por medición: 'clorhexidina' (los Tegaderm CHG son
# 'Transparente' para las personas), 'tegaderm' y 'duoderm' a secas (la marca
# tiene varias líneas), 'ringer'.
# Efecto en el envío: ninguno — los clientes activos con apósito tienen una
# entrada abierta en su diccionario (medido 2026-12-10). Es calidad del dato.
PACTIVOS_CONVENCION_ARBOL = {"aposito"}
_TIPOS_APOSITO = (
    ("Con Alginato", re.compile(r"alginat")),
    ("Con Plata", re.compile(r"\bplata\b|\bsilver\b|\bag\b|acticoat|\bargent")),
    ("Con Antimicrobiano", re.compile(r"antimicrob|phmb|polihexa|biguanid|\bdacc\b|sorbact|\bamd\b")),
    ("Hidrocoloides", re.compile(r"hidrocoloid|hydrocoll")),
    ("Hidrogel", re.compile(r"hidrogel|hydrogel|intrasite|\bnu-?gel\b")),
    ("Transparente", re.compile(r"transparent|\btransp\b|\bfilm\b|opsite|pelicula|hydrofilm")),
)


def aplicar_convencion_arbol(tax, tabla: str, pactivo: Optional[str],
                             comp: Optional[str], pres: Optional[str],
                             descripcion: Optional[str]) -> tuple:
    """Devuelve (comp, pres) con la convención del árbol para los pactivos de
    PACTIVOS_CONVENCION_ARBOL (hoy solo 'Aposito'). Cualquier otro pactivo pasa
    intacto. Ver el comentario de arriba para el porqué y lo medido."""
    pact_n = normalizar(pactivo or "")
    if pact_n not in PACTIVOS_CONVENCION_ARBOL:
        return comp, pres
    oficiales = {p.strip() for p in getattr(tax, "pres_por_pactivo", {}).get(pact_n, set())
                 if p and p.strip()}
    if len(oficiales) == 1:
        pres = next(iter(oficiales))
    if normalizar_valor(comp or "") in ("", "sincla", "sinclas"):
        glosa = normalizar(descripcion or "")
        tipos = [t for t, rx in _TIPOS_APOSITO if rx.search(glosa)]
        if len(tipos) == 1:
            cc = canonizar_comp(tax, tabla, pactivo, tipos[0])
            if cc and normalizar_valor(cc) not in ("sincla", "sinclas"):
                comp = cc
    return comp, pres
