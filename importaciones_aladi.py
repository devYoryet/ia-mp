#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Módulo legacy "Importaciones ALADI": publica la hoja «Prod Farm Revisados» del
Excel «Importaciones Aladi 29-30 2020-<Mes> <Año>» en Clásico y Prime.

Qué lee prime (ImportacionesAladiController):
    importaciones_total_aladi.importaciones   todas las filas (39 columnas, sin clave)
    importaciones_total_aladi.Fecha           el mes más reciente (ORDER BY datFecha DESC)
Hasta dic-2026 prime estaba en feb-2025 y el clásico no tenía la tabla.

El Excel trae TODA la historia (2020 en adelante) y cada mes se revisa entero, así
que la carga no agrega "el mes nuevo": compara el Excel con lo publicado y aplica
solo la diferencia.

    1. Lee la hoja fila por fila y valida encabezados, fechas y largos.
    2. Normaliza cada fila al formato de la tabla (mismo formato que ya tenía prime,
       medido fila a fila: números en columnas de texto como los muestra Excel,
       «1,3000000928e+18» / «89670,18»; textos en columnas numéricas → vacío, salvo
       los decimales con coma «2,4» que se convierten a número).
    3. Huella de contenido por fila (las 38 columnas, sin el Id). El Id no sirve de
       clave: es un correlativo propio de la tabla y el «Corr» del Excel se repite.
    4. Por servidor (clásico primero, prime después):
         - sin cambios           → no escribe nada
         - pocos cambios         → una transacción: borra las filas que ya no están e
                                   inserta las nuevas (lo habitual: un mes ≈ 1.500 filas)
         - primera carga, estructura distinta o cambios masivos
                                 → reemplazo completo: tabla de paso cargada por lotes
                                   con pausas, verificada, y RENAME atómico; la versión
                                   anterior queda en importaciones_respaldo.
       Antes de confirmar se relee la tabla y la huella completa debe ser idéntica al
       Excel; si no, no se confirma.
    5. Agrega a Fecha los meses que falten (al final, solo si todo validó).

La carga no produce picos: lotes de 1.000 filas con pausa, espera si el servidor
está ocupado (Threads_running), RENAME con lock_wait_timeout corto (prime trae 1
año por defecto: un RENAME detrás de una consulta larga encolaría a todos) y un
GET_LOCK para que no corran dos cargas a la vez.

Re-subir un Excel anterior revierte (con --permitir-anterior): el archivo es el respaldo.

Uso:
    python importaciones_aladi.py "<ruta>/Importaciones Aladi 29-30 2020-Sep 2026 v1.xlsx"
    python importaciones_aladi.py <archivo> --simular            # informa sin escribir
    python importaciones_aladi.py <archivo> --servidores clasico
Tokens de fin para el panel: FINALIZADO EXITOSAMENTE / ERROR CRÍTICO
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

ESQUEMA = "importaciones_total_aladi"
TABLA = "importaciones"
TABLA_FECHA = "Fecha"
HOJA = "Prod Farm Revisados"

MESES = ("Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto",
         "Septiembre", "Octubre", "Noviembre", "Diciembre")
_MESES_CORTOS = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8,
                 "sep": 9, "set": 9, "oct": 10, "nov": 11, "dic": 12}

# (encabezado del Excel, columna de la tabla, tipo, largo VARCHAR)
#   id = no se guarda (el Id es un correlativo propio de la tabla)
#   txt / num (DOUBLE) / fecha (DATETIME)
COLUMNAS: tuple[tuple[str, str, str, int], ...] = (
    ("Corr", "Id", "id", 0),
    ("Importador", "Importador", "txt", 255),
    ("Rut Importador", "rut_importador", "txt", 255),
    ("País Origen", "pais_origen", "txt", 255),
    ("País Adquisición", "pais_adquisicion", "txt", 255),
    ("Vía Transporte", "via_transporte", "txt", 255),
    ("Puerto Embarque", "puerto_embarque", "txt", 255),
    ("Puerto Desembarque", "puerto_desembarque", "txt", 255),
    ("Fecha Aceptacion", "fecha_aceptacion", "fecha", 0),
    ("CIA Transportadora", "cia_transportadora", "txt", 255),
    ("Moneda", "Moneda", "txt", 255),
    ("Valor flete", "valor_flete", "num", 0),
    ("Gravamen", "Gravamen", "num", 0),
    ("Total Peso", "total_peso", "num", 0),
    ("Tipo bulto", "tipo_bulto", "txt", 255),
    ("Cantidad bulto", "cantidad_bulto", "num", 0),
    # Prime las tenía en 255 y cortó 3.423 descripciones PHT (el Excel llega a 411).
    ("Descripción mercancía", "descripcion_mercancia", "txt", 500),
    ("Codigo 1", "codigo", "txt", 255),
    ("Clave Pht", "clave_pht", "txt", 500),
    ("Descripcion Mercancia PHT", "descripcion_mercancia_pht", "txt", 1000),
    ("P Activo Pht", "p_activo_pht", "txt", 255),
    ("Cantidad mercancia/Kilos", "cantidad_mercancia", "num", 0),
    ("Precio Uni. Fob", "precio_unidad", "num", 0),
    ("Unidades", "Unidades", "num", 0),
    ("Descr. Observacion", "observacion", "txt", 255),
    ("Descr. Observacion 2", "observacion2", "txt", 255),
    ("Descr. Observacion 3", "observacion3", "txt", 255),
    ("Descr. Observacion 4", "observacion4", "txt", 255),
    ("Codigo Arancel Armo.", "codigo_arancel_armo", "txt", 255),
    ("Codigo Arancel SubGrupo.", "codigo_arancel_subgrupo", "txt", 255),
    ("Valor Cif", "valor_cif", "num", 0),
    ("Porcentaje Advalorem", "porcentaje_advalorem", "num", 0),
    ("Monto Cuenta Advalorem", "monto_cuenta_advalorem", "num", 0),
    ("Monto Impuesto Otro", "monto_impuesto_otro", "txt", 255),
    ("Porcentaje Otro", "porcentaje_otro", "num", 0),
    ("Fob Item", "fob_item", "num", 0),
    ("Seguro del Item", "seguro_del_item", "txt", 255),
    ("Precio Unitario", "precio_unitario", "num", 0),
    ("Prec_Unit_FOB_PHT", "Prec_Unit_FOB_PHT", "num", 0),
)
COLS_BD = tuple(c for _, c, _, _ in COLUMNAS)            # 39, con Id
COLS_DATOS = COLS_BD[1:]                                   # 38, las de la huella
TIPOS = tuple(t for _, _, t, _ in COLUMNAS[1:])
I_FECHA = COLS_DATOS.index("fecha_aceptacion")

LOTE = int(os.getenv("ALADI_LOTE", "1000"))
PAUSA_LOTE = float(os.getenv("ALADI_PAUSA_LOTE", "0.05"))
HILOS_OCUPADO = int(os.getenv("ALADI_HILOS_OCUPADO", "20"))   # normal medido: ~3
MAX_INCREMENTAL = int(os.getenv("ALADI_MAX_INCREMENTAL", "20000"))
LOCK_WAIT = int(os.getenv("ALADI_LOCK_WAIT", "10"))
NOMBRE_LOCK = "importaciones_aladi_carga"


class ErrorCarga(Exception):
    pass


# ============================================================ NORMALIZACIÓN ===

def _clave(texto: str) -> str:
    """Encabezado comparable: sin tildes, sin signos, minúsculas, espacios simples."""
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t.lower()).split())


_REEMPLAZOS = str.maketrans({"�": "?", "–": "-", "—": "-", "‘": "'", "’": "'",
                             "“": '"', "”": '"', "…": "...", "​": ""})


def a_latin1(s: str) -> str:
    """Prime guarda en latin1 con modo estricto: un carácter fuera de latin1 haría fallar
    el INSERT. Los que trae el Excel son '�' (una tilde ya perdida): pasan a '?',
    igual que en lo que ya estaba publicado."""
    s = s.translate(_REEMPLAZOS)
    return s.encode("latin-1", errors="replace").decode("latin-1")


def numero_como_excel(v: float) -> str:
    """Número en una columna de texto, con el formato 'General' de Excel en español
    (como quedó en prime): enteros tal cual; ≥ 1e11 en notación científica con 11
    cifras significativas ('1,3000000928e+18'); decimales con coma ('89670,18')."""
    if v != v or v in (float("inf"), float("-inf")):
        return str(v)
    if abs(v) >= 1e11:
        mantisa, exp = f"{v:.10e}".split("e")
        mantisa = mantisa.rstrip("0").rstrip(".")
        return f"{mantisa}e{exp}".replace(".", ",")
    if float(v).is_integer():
        return str(int(v))
    return f"{v:.11g}".replace(".", ",")


def a_texto(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return numero_como_excel(float(v)) if abs(v) >= 1e11 else str(v)
    if isinstance(v, float):
        return numero_como_excel(v)
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d") if v.time() == datetime.min.time() else v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.isoformat()
    return a_latin1(str(v))


_NUM_COMA = re.compile(r"-?\d+(,\d+)?")
_NUM_PUNTO = re.compile(r"-?\d+\.\d+")


def a_numero(v) -> float | None:
    """None si no es un número: 'S/Dato', '25mg', 'Ampolla' quedan vacíos, como en prime.
    Los decimales con coma ('2,4') sí se convierten: prime los había perdido."""
    if v is None or isinstance(v, (datetime, date)):
        return None
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if _NUM_COMA.fullmatch(s):
        return float(s.replace(",", "."))
    if _NUM_PUNTO.fullmatch(s):
        return float(s)
    return None


_FORMATOS_FECHA = ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S")


def a_fecha(v) -> datetime | None:
    if isinstance(v, datetime):
        return v.replace(microsecond=0)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    if isinstance(v, str):
        s = v.strip()
        for fmt in _FORMATOS_FECHA:
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                pass
    return None


@dataclass
class Calidad:
    """Lo que la normalización cambió respecto del Excel (va al informe)."""
    texto_a_vacio: Counter = field(default_factory=Counter)      # columna -> celdas
    ejemplos_vacio: dict = field(default_factory=dict)
    coma_a_numero: Counter = field(default_factory=Counter)
    caracteres: Counter = field(default_factory=Counter)        # columna -> celdas con '?'


def normalizar(fila: tuple, calidad: Calidad | None = None) -> tuple:
    """Fila del Excel (39 celdas, con Corr) -> 38 valores de la tabla (sin Id)."""
    salida = []
    for j, tipo in enumerate(TIPOS, start=1):
        v = fila[j] if j < len(fila) else None
        col = COLS_BD[j]
        if tipo == "num":
            n = a_numero(v)
            if calidad is not None and isinstance(v, str) and v.strip():
                if n is None:
                    calidad.texto_a_vacio[col] += 1
                    calidad.ejemplos_vacio.setdefault(col, Counter())[v.strip()[:20]] += 1
                else:
                    calidad.coma_a_numero[col] += 1
            salida.append(n)
        elif tipo == "fecha":
            salida.append(a_fecha(v))
        else:
            t = a_texto(v)
            if calidad is not None and isinstance(v, str) and t != v:
                calidad.caracteres[col] += 1
            salida.append(t)
    return tuple(salida)


def huella(datos: tuple) -> bytes:
    """Huella del contenido (38 valores, sin Id). repr de float es exacto, así que un
    valor leído de vuelta desde MySQL (DOUBLE/DATETIME/VARCHAR) da la misma huella."""
    return hashlib.blake2b(repr(datos).encode("utf-8"), digest_size=16).digest()


def mes_del_nombre(nombre: str) -> str | None:
    """'Importaciones Aladi 29-30 2020-Sep 2026 v1.xlsx' -> '2026-09' (último 'Mes Año')."""
    base = os.path.basename(nombre or "").lower()
    hallados = re.findall(r"(ene|feb|mar|abr|may|jun|jul|ago|sep|set|oct|nov|dic)[a-z]*\.?[\s_-]*(20\d{2})", base)
    if not hallados:
        return None
    mes, anio = hallados[-1]
    return f"{anio}-{_MESES_CORTOS[mes]:02d}"


def nombre_mes(yyyy_mm: str) -> str:
    anio, mes = yyyy_mm.split("-")
    return f"{MESES[int(mes) - 1]} {anio}"


# ================================================================ LECTURA ===

@dataclass
class Excel:
    filas: list[tuple]                 # normalizadas, 38 valores, en el orden del Excel
    huellas: list[bytes]
    por_mes: Counter                   # 'YYYY-MM' -> filas
    calidad: Calidad
    hoja: str
    max_largo: dict                    # columna -> largo máximo


def _buscar_hoja(wb) -> str:
    for nombre in wb.sheetnames:
        if _clave(nombre) == _clave(HOJA):
            return nombre
    candidatas = [n for n in wb.sheetnames if "farm" in _clave(n) and "revisad" in _clave(n)]
    if len(candidatas) == 1:
        return candidatas[0]
    raise ErrorCarga(f"el archivo no tiene la hoja «{HOJA}». Hojas encontradas: {', '.join(wb.sheetnames)}")


def validar_encabezados(cabecera: tuple) -> None:
    esperados = [e for e, _, _, _ in COLUMNAS]
    reales = list(cabecera[:len(esperados)])
    malos = [f"columna {i + 1}: se esperaba «{e}» y viene «{r}»"
             for i, (e, r) in enumerate(zip(esperados, reales + [None] * len(esperados))) if _clave(e) != _clave(r)]
    if malos:
        raise ErrorCarga("los títulos de la hoja no son los esperados (no se cargó nada):\n   "
                         + "\n   ".join(malos[:8]) + ("\n   ..." if len(malos) > 8 else ""))
    extra = [c for c in cabecera[len(esperados):] if c not in (None, "")]
    if extra:
        raise ErrorCarga(f"la hoja trae columnas adicionales después de «{esperados[-1]}»: {extra[:5]}")


def leer_excel(ruta: str, log=print) -> Excel:
    import openpyxl  # el panel ya lo tiene; se importa aquí para que las pruebas no lo exijan

    t0 = time.time()
    wb = openpyxl.load_workbook(ruta, read_only=True, data_only=True)
    try:
        hoja = _buscar_hoja(wb)
        it = wb[hoja].iter_rows(values_only=True)
        try:
            cabecera = next(it)
        except StopIteration:
            raise ErrorCarga(f"la hoja «{hoja}» está vacía") from None
        validar_encabezados(cabecera)
        calidad = Calidad()
        filas, huellas, por_mes = [], [], Counter()
        max_largo: dict = defaultdict(int)
        sin_fecha = []
        n_cols = len(COLUMNAS)
        for nfila, crudo in enumerate(it, start=2):
            crudo = tuple(crudo[:n_cols])
            if all(v is None or (isinstance(v, str) and not v.strip()) for v in crudo):
                continue
            datos = normalizar(crudo, calidad)
            if datos[I_FECHA] is None:
                sin_fecha.append(f"fila {nfila}: «{crudo[COLS_BD.index('fecha_aceptacion')]}»")
                continue
            for j, v in enumerate(datos):
                if isinstance(v, str) and len(v) > max_largo[COLS_DATOS[j]]:
                    max_largo[COLS_DATOS[j]] = len(v)
            filas.append(datos)
            huellas.append(huella(datos))
            por_mes[datos[I_FECHA].strftime("%Y-%m")] += 1
            if len(filas) % 25000 == 0:
                log(f"   leídas {len(filas):,} filas...")
    finally:
        wb.close()
    if sin_fecha:
        raise ErrorCarga(f"{len(sin_fecha)} filas sin «Fecha Aceptacion» válida (no se cargó nada): "
                         + "; ".join(sin_fecha[:5]))
    if not filas:
        raise ErrorCarga(f"la hoja «{hoja}» no tiene filas de datos")
    largos = {c: l for _, c, t, l in COLUMNAS if t == "txt"}
    excedidos = [f"{c} ({max_largo[c]} > {largos[c]})" for c in largos if max_largo.get(c, 0) > largos[c]]
    if excedidos:
        raise ErrorCarga("textos más largos que la columna de la tabla: " + ", ".join(excedidos))
    log(f"   hoja «{hoja}»: {len(filas):,} filas, {min(por_mes)} a {max(por_mes)} "
        f"({len(por_mes)} meses), leída en {time.time() - t0:.0f} s")
    return Excel(filas, huellas, por_mes, calidad, hoja, dict(max_largo))


# ================================================================= ESTADO BD ===

def _existe(cn, tabla: str) -> bool:
    with cn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM information_schema.tables WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
                    (ESQUEMA, tabla))
        return bool(cur.fetchone()[0])


def ddl_tabla(nombre: str) -> str:
    defs = []
    for _, col, tipo, largo in COLUMNAS:
        sql = {"id": "int(11)", "num": "double", "fecha": "datetime"}.get(tipo, f"varchar({largo})")
        defs.append(f"  `{col}` {sql} DEFAULT NULL")
    defs.append("  KEY `Importador` (`Importador`)")
    defs.append("  KEY `idx_id` (`Id`)")
    # latin1 como la tabla que ya leía prime; los valores se normalizan a latin1.
    return f"CREATE TABLE `{ESQUEMA}`.`{nombre}` (\n" + ",\n".join(defs) + "\n) ENGINE=InnoDB DEFAULT CHARSET=latin1"


def estructura_distinta(cn, tabla: str) -> str | None:
    """None si la tabla tiene exactamente las columnas, tipos, largos e índice esperados."""
    with cn.cursor() as cur:
        cur.execute("""SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns
                       WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION""", (ESQUEMA, tabla))
        reales = [(c, t.lower(), l) for c, t, l in cur.fetchall()]
        cur.execute("SELECT COUNT(*) FROM information_schema.statistics WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
                    "AND INDEX_NAME='idx_id'", (ESQUEMA, tabla))
        con_indice = bool(cur.fetchone()[0])
    esperadas = [(c, {"id": "int", "num": "double", "fecha": "datetime"}.get(t, "varchar"), l or None)
                 for _, c, t, l in COLUMNAS]
    if [c for c, _, _ in reales] != [c for c, _, _ in esperadas]:
        return "columnas distintas"
    for (c, t, l), (_, te, le) in zip(reales, esperadas):
        if t != te or (te == "varchar" and int(l or 0) != le):
            return f"{c}: {t}({l}) en vez de {te}({le})"
    if not con_indice:
        return "falta el índice idx_id"
    return None


@dataclass
class Publicado:
    existe: bool
    filas: int = 0
    por_mes: Counter = field(default_factory=Counter)
    por_huella: dict = field(default_factory=dict)       # huella -> [Id, ...]
    mes_de_id: dict = field(default_factory=dict)        # Id -> 'YYYY-MM' (informe de quitadas)
    max_id: int = 0
    ids_ok: bool = True                                  # Ids únicos y no nulos
    estructura: str | None = None                         # motivo si no es la esperada


def leer_publicado(cn, tabla: str | None = None) -> Publicado:
    """Huellas de lo publicado, leídas en streaming (no guarda las filas)."""
    import pymysql

    tabla = tabla or TABLA
    if not _existe(cn, tabla):
        return Publicado(existe=False)
    pub = Publicado(existe=True, estructura=estructura_distinta(cn, tabla))
    cols = ",".join(f"`{c}`" for c in COLS_BD)
    por_huella: dict = defaultdict(list)
    vistos: set = set()
    with cn.cursor(pymysql.cursors.SSCursor) as cur:
        cur.execute(f"SELECT {cols} FROM `{ESQUEMA}`.`{tabla}`")
        while True:
            lote = cur.fetchmany(20000)
            if not lote:
                break
            for fila in lote:
                id_, datos = fila[0], tuple(fila[1:])
                por_huella[huella(datos)].append(id_)
                f = datos[I_FECHA]
                mes = f.strftime("%Y-%m") if f else "sin fecha"
                pub.por_mes[mes] += 1
                pub.mes_de_id[id_] = mes
                pub.filas += 1
                if id_ is None or id_ in vistos:
                    pub.ids_ok = False
                else:
                    vistos.add(id_)
                    pub.max_id = max(pub.max_id, int(id_))
    pub.por_huella = dict(por_huella)
    return pub


# ================================================================== PLAN ===

@dataclass
class Plan:
    insertar: list[int]          # índices de excel.filas a insertar (en orden del Excel)
    borrar: list[int]            # Ids a borrar
    iguales: int
    estrategia: str              # 'sin cambios' | 'incremental' | 'completa'
    motivo: str


def planificar(excel: Excel, pub: Publicado) -> Plan:
    if not pub.existe:
        return Plan(list(range(len(excel.filas))), [], 0, "completa", "la tabla no existe: se crea")
    por_huella_excel: dict = defaultdict(list)
    for i, h in enumerate(excel.huellas):
        por_huella_excel[h].append(i)
    insertar, borrar, iguales = [], [], 0
    for h in set(por_huella_excel) | set(pub.por_huella):
        e, b = por_huella_excel.get(h, []), pub.por_huella.get(h, [])
        n = min(len(e), len(b))
        iguales += n
        insertar.extend(e[n:])
        borrar.extend(b[n:])
    insertar.sort()
    borrar.sort()
    cambios = len(insertar) + len(borrar)
    limite = max(MAX_INCREMENTAL, len(excel.filas) // 5)
    if pub.estructura:
        estrategia, motivo = "completa", f"la estructura de la tabla no es la esperada ({pub.estructura})"
    elif not pub.ids_ok:
        estrategia, motivo = "completa", "la tabla tiene Id repetidos o vacíos"
    elif cambios == 0:
        estrategia, motivo = "sin cambios", "lo publicado ya es igual al Excel"
    elif cambios > limite:
        estrategia, motivo = "completa", f"{cambios:,} filas cambian (más de {limite:,})"
    else:
        estrategia, motivo = "incremental", f"{cambios:,} filas cambian"
    return Plan(insertar, borrar, iguales, estrategia, motivo)


def revisar_contra_publicado(excel: Excel, pub: Publicado, servidor: str, permitir_anterior: bool,
                             forzar: bool, log=print) -> None:
    """Freno ante un archivo equivocado: más antiguo, recortado o con meses perdidos."""
    if not pub.existe or not pub.filas:
        return
    meses_pub = [m for m in pub.por_mes if m != "sin fecha"]
    ult_excel, ult_pub = max(excel.por_mes), max(meses_pub) if meses_pub else ""
    if ult_excel < ult_pub and not permitir_anterior:
        raise ErrorCarga(f"{servidor}: el Excel llega a {ult_excel} y lo publicado a {ult_pub}. "
                         "Es un archivo más antiguo: no se carga (para revertir a propósito: --permitir-anterior).")
    problemas = []
    if len(excel.filas) < 0.9 * pub.filas:
        problemas.append(f"el Excel trae {len(excel.filas):,} filas y lo publicado tiene {pub.filas:,}")
    # Solo dentro del rango del Excel: los meses posteriores a su último mes los cubre el
    # freno de "archivo más antiguo" (y en una reversión a propósito faltan por definición).
    perdidos = sorted(m for m in meses_pub if m not in excel.por_mes and m <= ult_excel)
    if perdidos:
        problemas.append(f"meses publicados que el Excel no trae: {', '.join(perdidos[:12])}")
    if problemas and not forzar:
        raise ErrorCarga(f"{servidor}: " + "; ".join(problemas)
                         + ". ¿Es el archivo correcto? No se cargó nada (para cargarlo igual: --forzar).")
    for p in problemas:
        log(f"   AVISO {servidor}: {p} (se carga igual por --forzar)")
    bajas = [f"{m} ({pub.por_mes[m]:,}→{excel.por_mes.get(m, 0):,})" for m in sorted(meses_pub)
             if excel.por_mes.get(m, 0) < 0.7 * pub.por_mes[m]]
    if bajas:
        log(f"   AVISO {servidor}: meses que bajan más de 30 %: {', '.join(bajas[:10])}")


# =============================================================== ESCRITURA ===

def _hilos_ocupados(cn) -> int:
    with cn.cursor() as cur:
        cur.execute("SHOW GLOBAL STATUS LIKE 'Threads_running'")
        return int(cur.fetchone()[1])


def _esperar_si_ocupado(cn, servidor: str, log) -> None:
    """Si el servidor está con carga, espera (hasta 2 min) antes del lote siguiente."""
    for intento in range(60):
        n = _hilos_ocupados(cn)
        if n <= HILOS_OCUPADO:
            return
        if intento == 0:
            log(f"   {servidor}: servidor ocupado ({n} consultas en curso); se espera para no recargarlo")
        time.sleep(2)


def _insertar(cn, tabla: str, primer_id: int, datos: list[tuple], servidor: str, log,
              commit_por_lote: bool) -> None:
    """INSERT multi-fila por lotes de LOTE, con pausa entre lotes. Ids correlativos desde
    `primer_id`; cada lote se arma al vuelo para no duplicar las filas en memoria."""
    cols = ",".join(f"`{c}`" for c in COLS_BD)
    marca = "(" + ",".join(["%s"] * len(COLS_BD)) + ")"
    total = len(datos)
    with cn.cursor() as cur:
        for i in range(0, total, LOTE):
            lote = datos[i:i + LOTE]
            valores = []
            for k, fila in enumerate(lote):
                valores.append(primer_id + i + k)
                valores.extend(fila)
            cur.execute(f"INSERT INTO `{ESQUEMA}`.`{tabla}` ({cols}) VALUES " + ",".join([marca] * len(lote)),
                        valores)
            if commit_por_lote:
                cn.commit()
            hechas = min(i + LOTE, total)
            if hechas % 20000 < LOTE or hechas == total:
                log(f"   {servidor}: {hechas:,}/{total:,} filas escritas")
            if (i // LOTE) % 10 == 9:
                _esperar_si_ocupado(cn, servidor, log)
            time.sleep(PAUSA_LOTE)


def _verificar(cn, tabla: str, excel: Excel, servidor: str) -> None:
    """La tabla debe tener exactamente el mismo multiconjunto de huellas que el Excel."""
    pub = leer_publicado(cn, tabla)
    esperado = Counter(excel.huellas)
    real = Counter({h: len(ids) for h, ids in pub.por_huella.items()})
    if real != esperado or pub.filas != len(excel.filas):
        faltan = sum((esperado - real).values())
        sobran = sum((real - esperado).values())
        raise ErrorCarga(f"{servidor}: la verificación fila a fila falló ({pub.filas:,} filas; "
                         f"faltan {faltan:,} y sobran {sobran:,} respecto del Excel)")
    if not pub.ids_ok:
        raise ErrorCarga(f"{servidor}: quedaron Id repetidos o vacíos")


def _renombrar(cn, sql: str, servidor: str, log) -> None:
    """RENAME con espera de bloqueo corta y reintentos: nunca encola a los lectores."""
    import pymysql

    with cn.cursor() as cur:
        cur.execute(f"SET SESSION lock_wait_timeout = {LOCK_WAIT}")
        for intento in range(1, 7):
            try:
                cur.execute(sql)
                return
            except pymysql.err.OperationalError as exc:
                if exc.args and exc.args[0] == 1205 and intento < 6:
                    log(f"   {servidor}: la tabla está en uso; reintento {intento} en 10 s")
                    time.sleep(10)
                    continue
                raise


def reemplazo_completo(cn, excel: Excel, existe: bool, servidor: str, log) -> None:
    nueva, respaldo = f"{TABLA}_nueva", f"{TABLA}_respaldo"
    with cn.cursor() as cur:
        cur.execute(f"DROP TABLE IF EXISTS `{ESQUEMA}`.`{nueva}`")
        cur.execute(ddl_tabla(nueva))
    cn.commit()
    try:
        _insertar(cn, nueva, 1, excel.filas, servidor, log, commit_por_lote=True)
        _verificar(cn, nueva, excel, servidor)
        log(f"   {servidor}: tabla de paso verificada fila a fila ({len(excel.filas):,} filas)")
        with cn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS `{ESQUEMA}`.`{respaldo}`")
        if existe:
            _renombrar(cn, f"RENAME TABLE `{ESQUEMA}`.`{TABLA}` TO `{ESQUEMA}`.`{respaldo}`, "
                           f"`{ESQUEMA}`.`{nueva}` TO `{ESQUEMA}`.`{TABLA}`", servidor, log)
            log(f"   {servidor}: publicada (cambio atómico); la versión anterior queda en {ESQUEMA}.{respaldo}")
        else:
            _renombrar(cn, f"RENAME TABLE `{ESQUEMA}`.`{nueva}` TO `{ESQUEMA}`.`{TABLA}`", servidor, log)
            log(f"   {servidor}: tabla {ESQUEMA}.{TABLA} creada")
    except Exception:
        with cn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS `{ESQUEMA}`.`{nueva}`")
        cn.commit()
        raise


def aplicar_incremental(cn, excel: Excel, plan: Plan, pub: Publicado, servidor: str, log) -> None:
    """Una sola transacción: lo publicado nunca queda a medias. Los lectores no se bloquean
    (InnoDB les sirve la versión anterior hasta el COMMIT)."""
    try:
        with cn.cursor() as cur:
            for i in range(0, len(plan.borrar), LOTE):
                ids = plan.borrar[i:i + LOTE]
                cur.execute(f"DELETE FROM `{ESQUEMA}`.`{TABLA}` WHERE Id IN ({','.join(['%s'] * len(ids))})", ids)
        nuevas = [excel.filas[i] for i in plan.insertar]
        _insertar(cn, TABLA, pub.max_id + 1, nuevas, servidor, log, commit_por_lote=False)
        _verificar(cn, TABLA, excel, servidor)          # dentro de la transacción
        cn.commit()
    except Exception:
        cn.rollback()
        raise
    log(f"   {servidor}: {len(plan.borrar):,} filas quitadas y {len(nuevas):,} agregadas en una transacción; "
        "verificada fila a fila")


def sincronizar_fecha(cn, meses: list[str], servidor: str, log, simular: bool,
                      revertir: bool = False) -> list[str]:
    """Agrega a Fecha los meses del Excel que falten, en orden. Solo borra en una reversión a
    propósito (--permitir-anterior): los meses posteriores al Excel, para que prime no muestre
    un mes que ya no tiene datos."""
    if not _existe(cn, TABLA_FECHA):
        if simular:
            log(f"   [simulación] {servidor}: se crearía {ESQUEMA}.{TABLA_FECHA} con {len(meses)} meses")
            return meses
        with cn.cursor() as cur:
            cur.execute(f"""CREATE TABLE `{ESQUEMA}`.`{TABLA_FECHA}` (
                              `Id` int(11) NOT NULL AUTO_INCREMENT,
                              `strNombreFecha` varchar(255) NOT NULL,
                              `datFecha` varchar(255) NOT NULL,
                              PRIMARY KEY (`Id`)
                            ) ENGINE=InnoDB DEFAULT CHARSET=latin1""")
        cn.commit()
    with cn.cursor() as cur:
        cur.execute(f"SELECT datFecha FROM `{ESQUEMA}`.`{TABLA_FECHA}`")
        existentes = {str(r[0])[:7] for r in cur.fetchall()}
    faltan = [m for m in sorted(meses) if m not in existentes]
    posteriores = sorted(m for m in existentes if m > max(meses))
    if revertir and posteriores:
        if not simular:
            with cn.cursor() as cur:
                cur.execute(f"DELETE FROM `{ESQUEMA}`.`{TABLA_FECHA}` WHERE LEFT(datFecha, 7) > %s", (max(meses),))
            cn.commit()
        log(f"   {'[simulación] ' if simular else ''}{servidor} {TABLA_FECHA}: reversión, se quitan los meses "
            f"posteriores al Excel: {', '.join(posteriores)}")
    elif posteriores:
        log(f"   AVISO {servidor} {TABLA_FECHA}: tiene meses posteriores al Excel ({', '.join(posteriores)})")
    if faltan and not simular:
        with cn.cursor() as cur:
            cur.executemany(f"INSERT INTO `{ESQUEMA}`.`{TABLA_FECHA}` (strNombreFecha, datFecha) VALUES (%s, %s)",
                            [(nombre_mes(m), m) for m in faltan])
        cn.commit()
    if faltan:
        rango = faltan[0] if len(faltan) == 1 else f"{faltan[0]} a {faltan[-1]}"
        log(f"   {'[simulación] ' if simular else ''}{servidor} {TABLA_FECHA}: "
            f"{len(faltan)} meses agregados ({rango}); último: {nombre_mes(max(meses))}")
    else:
        log(f"   {servidor} {TABLA_FECHA}: ya tenía todos los meses; último: {nombre_mes(max(meses))}")
    return faltan


# ================================================================ INFORME ===

def cambios_por_mes(excel: Excel, plan: Plan, pub: Publicado) -> list[str]:
    """'2026-09 +1.543/-0', del mes más reciente al más antiguo, solo los meses con movimiento."""
    mas = Counter(excel.filas[i][I_FECHA].strftime("%Y-%m") for i in plan.insertar)
    menos = Counter(pub.mes_de_id.get(i, "?") for i in plan.borrar)
    return [f"{m} +{mas[m]:,}/-{menos[m]:,}" for m in sorted(set(mas) | set(menos), reverse=True)]


def informe_calidad(excel: Excel, log) -> None:
    c = excel.calidad
    if c.coma_a_numero:
        log("   decimales con coma convertidos a número: "
            + ", ".join(f"{k} {v:,}" for k, v in c.coma_a_numero.most_common()))
    if c.texto_a_vacio:
        log("   textos en columnas numéricas (quedan vacíos): "
            + ", ".join(f"{k} {v:,} ({', '.join(c.ejemplos_vacio[k])})" for k, v in c.texto_a_vacio.most_common()))
    if c.caracteres:
        log("   caracteres fuera de latin1 reemplazados por '?': "
            + ", ".join(f"{k} {v:,}" for k, v in c.caracteres.most_common()))


# ================================================================== FLUJO ===

def conexiones_por_defecto() -> dict:
    from cierre_adj import bd
    return {"clasico": bd.clasico, "prime": bd.prime}


def publicar(ruta: str, servidores=("clasico", "prime"), simular: bool = False, permitir_anterior: bool = False,
             forzar: bool = False, conexiones: dict | None = None, log=print) -> dict:
    conexiones = conexiones or conexiones_por_defecto()
    nombre = os.path.basename(ruta)
    log(f"== Importaciones ALADI: {nombre}{' (SIMULACIÓN: no se escribe nada)' if simular else ''}")
    log("== Paso 1: lectura y validación del Excel")
    excel = leer_excel(ruta, log)
    meses = sorted(excel.por_mes)
    ult = meses[-1]
    declarado = mes_del_nombre(nombre)
    if declarado and declarado != ult:
        log(f"   AVISO: el nombre dice {nombre_mes(declarado)} y los datos llegan a {nombre_mes(ult)}; "
            "manda lo que traen los datos")
    informe_calidad(excel, log)
    log("   filas por mes (últimos 6): " + ", ".join(f"{m} {excel.por_mes[m]:,}" for m in meses[-6:]))

    cns = {s: conexiones[s]() for s in servidores}
    resultado: dict = {"filas": len(excel.filas), "ultimo_mes": ult, "servidores": {}}
    try:
        primera = cns[servidores[0]]
        with primera.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 0)", (NOMBRE_LOCK,))
            if cur.fetchone()[0] != 1:
                raise ErrorCarga("ya hay otra carga de Importaciones ALADI en curso; esperar a que termine")

        log("== Paso 2: comparación con lo publicado")
        planes = {}
        for s, cn in cns.items():
            pub = leer_publicado(cn)
            revisar_contra_publicado(excel, pub, s, permitir_anterior, forzar, log)
            plan = planificar(excel, pub)
            planes[s] = (pub, plan)
            if pub.existe:
                ult_pub = max((m for m in pub.por_mes if m != "sin fecha"), default="—")
                log(f"   {s}: publicadas {pub.filas:,} filas (hasta {ult_pub}) · iguales {plan.iguales:,} · "
                    f"nuevas {len(plan.insertar):,} · quitadas {len(plan.borrar):,}")
            else:
                log(f"   {s}: la tabla {ESQUEMA}.{TABLA} no existe")
            log(f"   {s}: estrategia {plan.estrategia.upper()} ({plan.motivo})")
            if pub.existe and (plan.insertar or plan.borrar):
                por_mes = cambios_por_mes(excel, plan, pub)
                log(f"   {s}: cambios por mes ({len(por_mes)} meses): " + ", ".join(por_mes[:15])
                    + (" ..." if len(por_mes) > 15 else ""))

        log("== Paso 3: publicación" + (" (simulada)" if simular else ""))
        for s, cn in cns.items():
            pub, plan = planes[s]
            t0 = time.time()
            if simular or plan.estrategia == "sin cambios":
                log(f"   {s}: {'[simulación] ' if simular else ''}{plan.estrategia}")
            elif plan.estrategia == "incremental":
                aplicar_incremental(cn, excel, plan, pub, s, log)
            else:
                reemplazo_completo(cn, excel, pub.existe, s, log)
            if not simular and plan.estrategia != "sin cambios":
                log(f"   {s}: listo en {time.time() - t0:.0f} s")
            resultado["servidores"][s] = {"estrategia": plan.estrategia, "nuevas": len(plan.insertar),
                                          "quitadas": len(plan.borrar), "iguales": plan.iguales}

        log("== Paso 4: meses publicados (Fecha)")
        for s, cn in cns.items():
            resultado["servidores"][s]["meses_agregados"] = sincronizar_fecha(cn, meses, s, log, simular,
                                                                              revertir=permitir_anterior)
    finally:
        for cn in cns.values():
            try:
                cn.close()
            except Exception:  # noqa: BLE001
                pass
    return resultado


def estado_publicado(conexiones: dict | None = None) -> list[dict]:
    """Para el panel: filas, último mes de Fecha y rango por servidor."""
    conexiones = conexiones or conexiones_por_defecto()
    salida = []
    for s, fabrica in conexiones.items():
        item = {"servidor": s, "filas": None, "ultimo": None, "desde": None, "hasta": None, "error": None}
        try:
            cn = fabrica()
            try:
                if _existe(cn, TABLA):
                    with cn.cursor() as cur:
                        cur.execute(f"SELECT COUNT(*), MIN(fecha_aceptacion), MAX(fecha_aceptacion) "
                                    f"FROM `{ESQUEMA}`.`{TABLA}`")
                        n, mn, mx = cur.fetchone()
                        item.update(filas=int(n), desde=str(mn)[:10] if mn else None, hasta=str(mx)[:10] if mx else None)
                if _existe(cn, TABLA_FECHA):
                    with cn.cursor() as cur:
                        cur.execute(f"SELECT strNombreFecha FROM `{ESQUEMA}`.`{TABLA_FECHA}` ORDER BY datFecha DESC LIMIT 1")
                        r = cur.fetchone()
                        item["ultimo"] = r[0] if r else None
            finally:
                cn.close()
        except Exception as exc:  # noqa: BLE001
            item["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        salida.append(item)
    return salida


def main() -> int:
    ap = argparse.ArgumentParser(description="Publica Importaciones ALADI (hoja Prod Farm Revisados) en clásico y prime")
    ap.add_argument("archivo")
    ap.add_argument("--servidores", default="clasico,prime", help="clasico,prime (en ese orden)")
    ap.add_argument("--simular", action="store_true", help="compara e informa sin escribir")
    ap.add_argument("--permitir-anterior", action="store_true", help="permite cargar un Excel más antiguo (revertir)")
    ap.add_argument("--forzar", action="store_true", help="carga aunque el Excel traiga muchas menos filas o meses")
    ap.add_argument("--borrar-archivo", action="store_true", help="borra el Excel al terminar (subidas del panel)")
    a = ap.parse_args()

    t0 = time.time()

    def log(msg: str = "") -> None:
        print(f"[{datetime.now(ZoneInfo('America/Santiago')):%H:%M:%S}] {msg}", flush=True)

    servidores = tuple(s.strip() for s in a.servidores.split(",") if s.strip())
    try:
        if not os.path.exists(a.archivo):
            raise ErrorCarga(f"no existe el archivo {a.archivo}")
        if not a.archivo.lower().endswith((".xlsx", ".xlsm")):
            raise ErrorCarga("el archivo debe ser .xlsx o .xlsm (Excel 2007 en adelante)")
        r = publicar(a.archivo, servidores, a.simular, a.permitir_anterior, a.forzar, log=log)
    except ErrorCarga as exc:
        log(f"ERROR CRÍTICO: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        log(f"ERROR CRÍTICO: {type(exc).__name__}: {exc}")
        return 1
    finally:
        if a.borrar_archivo:
            try:
                os.remove(a.archivo)
            except OSError:
                pass
    detalle = "; ".join(f"{s} {v['estrategia']} (+{v['nuevas']:,} / -{v['quitadas']:,})"
                        for s, v in r["servidores"].items())
    log(f"Importaciones ALADI {'simuladas' if a.simular else 'publicadas'}: {r['filas']:,} filas hasta "
        f"{nombre_mes(r['ultimo_mes'])} · {detalle} · {time.time() - t0:.0f} s. FINALIZADO EXITOSAMENTE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
