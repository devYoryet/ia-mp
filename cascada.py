"""Cascada de clasificación, de la etapa más barata a la más cara.

  cruce Base   — ¿la descripción coincide con una OC REAL del catálogo?     GRATIS
  descarte     — ¿el código de rubro es uno siempre descartado?            GRATIS
  histórico    — ¿una persona ya clasificó una descripción idéntica?       GRATIS
  reglas       — ¿el texto contiene un pactivo conocido, inequívoco?       GRATIS
  Claude       — lo que queda: lo nuevo o ambiguo                          API

VERIFICACIÓN DE DESCARTES: el cruce Base va PRIMERO, antes del descarte por
rubro. Una coincidencia exacta con una orden de compra real es la señal más
fuerte de que la fila es un producto médico de interés — así un descarte por
rubro NO puede tapar un producto real. Es la red contra falsos negativos.
(Se probó un gate por "matchea un pactivo del catálogo" y se descartó: el
catálogo tiene pactivos NO médicos como "Servicio de Aseo" → ver
[[fallos-y-lecciones]].)

IMPORTANTE: cruce Base, histórico y reglas copian valores que YA están en el
sistema (clasificados por personas / de OC reales) — VERBATIM. Solo la salida de
Claude (texto libre) y la extracción desde la glosa se ajustan con `taxonomia`."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

import clasificador_claude as cc
import cruce_base
import descarte_modelo
import fuentes
import modelo_adjunto as madj
import modelo_marcas as mm
import modelo_pactivo as mp
import preclasificador
import reglas
import vetos_dinamicos
from reglas import PACTIVOS_NO_MATCH_DIRECTO, normalizar
from config import config
from descarte_items import COLUMNA_RUBRO
from taxonomia import Taxonomia

# Sensidiscos / sencidiscos / sensi discos (con o sin tilde, plural opcional) —
# discos de antibiograma. Descarte duro por palabra clave (ver veto en la cascada).
VETO_SENSIDISCOS = re.compile(r"sensi\s*disco|senci\s*disco", re.IGNORECASE)

# CAMINO 2 (#4b, medido 2026-06-23) — guardia de coherencia descripción↔rubro
# ANTES de descarte_item. Si la glosa del ítem NO trae producto (es solo una
# referencia a un anexo/línea/canasta) y el TÍTULO del tender es médico/farma,
# el descarte por rubro se apoya SOLO en un código (Item/Cod_Onu) que el
# comprador pudo asignar mal. En ese caso no se descarta por rubro: la cascada
# sigue hasta Claude, donde la regla Adjunto (recall-first) decide con el título
# completo. Medido: ~23/mes (0.02% de descarte_item), casi señal pura — el ruido
# de dispositivos se excluye solo (si la glosa nombra un producto, NO es "solo
# referencia"). Ver [[adjunto-fn-lever]].
_TITULO_MEDICO = re.compile(
    r"medicament|\bfarmac|f[áa]rmac|insumo.{0,8}(?:m[ée]dic|cl[íi]nic|salud|hospital|"
    r"enfermer)|quir[úu]rgic|odontolog|dental|vacuna|botiqu[íi]n|farmacia|veterinari",
    re.IGNORECASE,
)
# tokens que son SOLO referencia administrativa a un anexo (no producto)
_REF_ANEXO_TOK = re.compile(
    r"ver|anexo|adjunt[oa]?s?|seg[uú]n|listado|detalle|l[ií]nea|[íi]tem|canasta|"
    r"n[°ºo]|ee\.?tt|especificaci\w*|t[ée]rminos|referencia|planilla|requerimiento|"
    r"tecnic\w*|bases|punto|de|la|el|los|las|y|en|del",
    re.IGNORECASE,
)


def _glosa_solo_referencia(desc: str | None) -> bool:
    """True si la glosa es SOLO una referencia a anexo/línea (sin producto):
    tras quitar los tokens de referencia y números/símbolos quedan ≤6 letras."""
    d = desc or ""
    if not d.strip():
        return False
    resto = _REF_ANEXO_TOK.sub(" ", d)
    letras = re.sub(r"[^a-záéíóúñ]", "", resto.lower())
    return len(letras) <= 6

# VETOS DUROS por glosa — descartan ANTES de cualquier rama (igual molde que
# sensidiscos). Migran reglas largas del prompt (regla 385 consolidada) al
# código, sin costo extra en el prompt cacheable. Cada uno cubre un producto
# que en Pharmatender NO se clasifica nunca. Consolidados 2026-06-05.

# STENT (cualquier tipo: coronario, biliar, carotídeo, intracraneal) y TIRAS
# epsilométricas (=antibiograma en tira). Caso medido 2026-06-04: 83 FP/48h
# de 'Everolimus' por matchear el medicado del stent. NO confundir con TIRAS
# REACTIVAS de glucosa (esas tienen 'reactiv' + 'glucosa' y son válidas).
VETO_STENT_Y_TIRAS = re.compile(
    r"\b(?:stent|tira\s+epsilom[eé]tric|epsilometr[ií]a)\b",
    re.IGNORECASE,
)

# DETERMINACIONES MOLECULARES + MGIT (tubes o cualquier sufijo) + kits
# diagnósticos de microbiología. Insumos de lab clínico, no farma.
# 'mgit' standalone porque las glosas vienen 'MGIT Tbc Identification Test',
# 'MGIT 960', etc. — el sufijo varía.
VETO_LAB_NO_FARMA = re.compile(
    r"\b(?:determinaciones\s+moleculares|mgit|"
    r"kit\s+(?:de\s+)?diagn[oó]stico|kit\s+diagn[oó]stico|"
    r"reactivo\s+(?:de\s+)?microbiolog|cultivo\s+(?:para|de)\s+tbc)\b",
    re.IGNORECASE,
)

# OSTOMÍA: las glosas vienen en varios formatos ('bolsa drenable PARA colostomia',
# 'bolsa abierta colostomia', 'set ostomia'). Más fiable matchear el sustantivo
# colostom/ileostom/urostom directamente (con cualquier sufijo).
VETO_OSTOMIA = re.compile(
    r"\b(?:colostom\w*|ileostom\w*|urostom\w*|"
    r"bolsa\s+drenable\s+(?:de\s+)?ostom|set\s+(?:de\s+)?ostom)",
    re.IGNORECASE,
)

# TRAQUETUBO / tubo endotraqueal / cánula traqueal. Caso medido 2026-06-04:
# 6 falsos Adjunto por glosas "Traquetubo X.0, instrumental quirúrgico,
# Dispositivos médicos estériles, según especificaciones anex" — Claude
# tomó "según especificaciones anex" como Adjunto pero es instrumental.
VETO_TRAQUETUBO = re.compile(
    r"\b(?:traquetubo|tubo\s+(?:traqueal|endotraqueal)|c[aá]nula\s+traqueal|"
    r"c[aá]nula\s+endotraqueal)\b",
    re.IGNORECASE,
)

# AGUA OXIGENADA / peróxido de hidrógeno (cualquier concentración).
VETO_AGUA_OXIGENADA = re.compile(
    r"\b(?:agua\s+oxigenada|per[oó]xido\s+de\s+hidr[oó]geno|h2o2)\b",
    re.IGNORECASE,
)

# TEST DE SCHIRMER (oftalmología — test de lágrima).
VETO_TEST_SCHIRMER = re.compile(
    r"\btest\s+(?:de\s+)?schirmer\b",
    re.IGNORECASE,
)

# JABÓN LÍQUIDO en cualquier presentación. EXCEPCIÓN: 'jabón alcohol' o
# 'alcohol gel jabón' SÍ se clasifica (= Alcohol Gel). Por eso el veto solo
# aplica cuando la glosa tiene "jabón líquido"/"jabón de manos"/"jabón
# institucional" y NO menciona "alcohol gel".
VETO_JABON_NO_FARMA = re.compile(
    r"\b(?:jab[oó]n\s+(?:l[ií]quido|de\s+manos|institucional|de\s+glicerina|"
    r"perfumado|para\s+manos|para\s+ba[nñ]o|antibact|antis[eé]ptic|"
    r"neutro|para\s+ducha|infantil|kemikal))\b",
    re.IGNORECASE,
)
# Excepción al jabón: si la glosa menciona "alcohol gel" o un ANTISÉPTICO
# FARMA NOMBRADO (clorhexidina/povidona), NO vetar — esos sí son de interés
# (scrub quirúrgico). El antiséptico GENÉRICO sin principio nombrado sigue
# descarte. Igual exclusión que el veto dinámico jabon (id=823).
_JABON_EXCEPCION = re.compile(
    r"alcohol\s+(?:en\s+)?gel|clorhexidin|clorexidin|povidona|yodopovidona",
    re.IGNORECASE,
)

# INSUMOS QUIRÚRGICOS NO FARMA puntuales: stent + set de irrigación + azul
# tripán + Endosolv + agente disolvente endodóntico.
VETO_INSUMOS_PUNTUALES = re.compile(
    r"\b(?:set\s+(?:de\s+)?irrigaci[oó]n|azul\s+trip[aá]n|endosolv|"
    r"agente\s+disolvente\s+endod[oó]nt)\b",
    re.IGNORECASE,
)

# Sufijos que indican COMPUESTO (A-B o A-B-C) en vez del simple. Si modelo_marcas
# o modelo_pactivo predice un pactivo SIMPLE pero la glosa tiene uno de estos
# sufijos, no confiamos en la predicción y dejamos caer a Claude (que con la
# regla 270 arma el compuesto correcto). Caso medido 2026-06-05: 'Acerdil D'
# fue predicho como Lisinopril porque el histórico humano tiene 39 'Acerdil'
# simple vs solo 10 'Acerdil D' (desbalance que distorsiona la marca).
#
# IMPORTANTE: estos son DETECTORES en la glosa, no el nombre del pactivo final.
# El pactivo final que devuelve Claude SIEMPRE es el nombre del catálogo
# ('Lisinopril-Hidroclorotiazida'), NUNCA la abreviación ('Lisinopril-HCT').
# Confirmado con el usuario 2026-06-05.
SUFIJO_COMPUESTO = re.compile(
    r"(?:\s+D(?:\s|$|[.,])|"               # " D " o "X D" final o "X D,"
    r"\s+Plus\b|"                          # "X Plus"
    r"\bHCT\b|"                            # HCT (abrev. Hidroclorotiazida)
    r"\bHzda?\b|\bHidroclorotiazida\b|"    # Hzda / Hidroclorotiazida
    r"\bcompuest[oa]s?\b|"                 # 'compuesto', 'compuesta', 'compuestos'
    r"\bcpto\b|\bcompto\b|\bcpta\b|"       # abreviaciones: cpto, compto, cpta
    r"\bc/[a-z]|"                          # 'C/Hidroclorotiazida' tipo combinado
    r"\d+\s*/\s*\d+|"                      # dosis dual "10/12,5"
    r"\d+\s*-\s*\d+\s*mg|"                 # "10-12,5 mg"
    # 2026-06-08: dosis seguida de "/" + PALABRA (segundo principio activo)
    # Casos: "10 MG/ METFORMINA", "5G/ LIDOCAINA", "0,1/2,5%"
    r"\d+\s*(?:mg|g|mcg|ui|%)\s*/\s*[a-zA-Z]|"
    # Múltiples componentes separados por ";" con dosis: "AMLO 10 MG; VALS 160 MG; HCT 12,5 MG"
    r"\d+\s*(?:mg|g|mcg|ui|%)\s*;\s*\w+\s+\d|"
    # peroxido de benzoilo en glosa de Adapaleno
    r"\bper[oó]xido\s+de\s+benzoilo\b|"
    r"\+\s*\w+\s*\d+\s*(?:%|mg|g))",
    re.IGNORECASE,
)

# 'Cinta Adhesiva Médica' es el pactivo que más sobre-asigna modelo_pactivo:
# medido 7 FP/9 vía modelo_pactivo en 30d, y 20 FP/35 en 7d post-deploy.
# El 80% del error del modelo viene de este único pactivo. Si el modelo lo
# predice pero la glosa trae señales claras NO-médicas (oficina, ferretería,
# embalaje, uro test, masking, doble cara, fixomul→apósito, ENMASCARAR,
# CINTA DE PAPEL, CINTA METRICA, PASTA ADHESIVA), VETAR la predicción del
# modelo y dejar que la cascada siga (modelo_descarte/Claude). Criterio
# consolidado correcciones Carolina del 25/29-may, 01-jun y 03-jun.
VETO_CINTA_NO_MEDICA = re.compile(
    r"\b(?:embalaj?e|embalar|marbete|escritorio|oficina|enseñanza|ensenanza|"
    r"doble\s*(?:cara|contacto)|uro\s*test|urotest|construccion|construcción|"
    r"ferreter[ií]a|aislante|electric[ao]?|eléctric[ao]?|vulcani[sz]ante|"
    r"americana|duct\s*tape|masking|aseo|fixomul|"
    r"enmascarar|enmascara|enmascarado|cinta\s+de\s+papel|cinta\s+papel|"
    r"cinta\s+m[eé]trica|cinta\s+metro|pasta\s+adhesiva|cinta\s+vidrio|"
    r"cinta\s+(?:plastic|pl[áa]stica)|cinta\s+adhesiva\s+(?:enmascarar|papel|"
    r"de\s+vidrio|de\s+pintor)|"
    # Ampliación 2026-06-05: cintas de impresora/plotter/ribbon que el modelo
    # confundía como "Cinta Adhesiva Médica" (caso medido: 21 FP/día con
    # glosas tipo "702-0696 CINTA COLOR YMCKO 800300-350LA").
    r"ymcko|cinta\s+color|color\s+ymcko|"
    r"impresora|impresion|ribbon\b|tonner|toner|plotter|cinta\s+plotter|"
    r"cinta\s+(?:de\s+)?(?:imp|impresi[oó]n|toner|tinta))\b",
    re.IGNORECASE,
)

# AGUJA HIPODÉRMICA — IA confunde con 'Aguja de insulina'. Caso medido 18 FP/06-04:
# "AGUJA 19 X 1 1/2 HIPODERMICA DESECHABLE". Aguja hipodérmica genérica NO es la
# misma que aguja de insulina (calibre/uso distinto). Si el pactivo predicho es
# Aguja de insulina y la glosa dice 'hipoderm', anular y dejar caer a Claude.
VETO_AGUJA_HIPODERMICA_NO_INSULINA = re.compile(
    r"\b(?:aguja\s+hipoderm|hipoderm[ií]ca?)\b",
    re.IGNORECASE,
)

# EDTA, ácido tioglicólico, formol — reactivos de lab, NO 'Gel Conductor' ni
# pactivos farma. Caso medido 5 FP/06-04: "EDTA 7% SOLUCION FRASCO" → Gel
# Conductor (claude).
VETO_REACTIVOS_LAB = re.compile(
    r"\b(?:edta|[áa]cido\s+tioglic[oó]lico|tioglicolato|"
    r"formol\s+(?:tampon|buffer|para\s+(?:lab|biopsia))|"
    r"formalina)\b",
    re.IGNORECASE,
)

# CAMPO QUIRÚRGICO, MICROBRUSH, ACRÍLICO DENTAL — insumos no farma puntuales.
# Caso medido 06-04: 8 FP "Paquete Quirurgico" + 10 FP "Otros insumos Pisa".
VETO_NO_FARMA_PUNTUALES_2 = re.compile(
    r"\b(?:campo\s+quir[uú]rgico|microbrush|acr[ií]lico\s+dental|"
    r"banda\s+matriz\s+dental|carpule|composite\s+dental|fresa\s+dental|"
    r"goma\s+dique|spray\s+oclu)\b",
    re.IGNORECASE,
)

# 'Lubricante' en Pharmatender = SOLO lubricante íntimo/vaginal/personal/sexual.
# El catálogo activo lo mantiene por farmacia comunitaria. Pero la regla_diccionario
# matchea CUALQUIER 'lubricante' en la glosa, atrapando lubricantes industriales,
# aceites de turbina, DW-40, silicona para instrumental, etc. Veto amplio: si el
# pactivo predicho es 'Lubricante' y la glosa contiene palabras de uso
# industrial/instrumental, anular. Criterio Carolina 2026-06-02: "solo el íntimo".
# Ampliado 2026-06-03 tras 9 FP/11 medidos en 14d: empaquetadura, afloja tuercas,
# desoxidante, adhesivo, base de silicona, alimenticio, lubriclav, autoclave, NSF.
VETO_LUBRICANTE_NO_INTIMO = re.compile(
    r"\b(?:turbina|contra\s*[aá]ngulo|instrumental|"
    r"quir[uú]rgic\w*|"  # 2026-06-08: "LUBRICANTE INSTRUMENTOS QUIRÚRGICOS" (plural/género)
    r"sint[eé]tico|silicona\s*lubricante|aceite|"
    r"dw-?40|anticorrosivo|ferreter[ií]a|industrial|"
    r"motor|m[áa]quina|maquinaria|mec[áa]nic[oa]|"
    r"penetrante|grasa|esmeril|engranaj?e|sello|"
    r"spray\s+(?:lubricante|sintetico)|"
    r"empaquetadura(?:s)?|afloja\s*tuerca(?:s)?|desoxidante|"
    r"adhesivo|base\s+de\s+silicona|alimenticio|lubriclav|"
    r"autoclave|nsf|equipo|mantenimiento|"
    r"oxida(?:nte|cion|ción)|antioxidante|antifriccion|antifricción)\b",
    re.IGNORECASE,
)

# Veto de cosméticos NO farma (espuma de afeitar, bálsamo post-afeitado, etc.)
# Caso medido 2026-06-08: "ESPUMA DE AFEITAR SENSITIVE" → Espuma (FP).
# "BÁLSAMO POST-AFEITADO" → Glicerina (FP). "Alcohol de Quemar uso dental" →
# Alcohol Gel (FP). NO son productos farma vendibles.
VETO_COSMETICO_NO_FARMA = re.compile(
    r"\b(?:espuma\s+(?:de\s+)?afeitar|b[aá]lsamo\s+(?:post[\s-]*)?afeitad\w*|"
    r"after[\s-]*shave|alcohol\s+(?:de\s+)?quemar|"
    r"crema\s+de\s+afeitar|gel\s+(?:de\s+)?afeitar|"
    r"jab[oó]n\s+de\s+afeitar|loci[oó]n\s+after\s*shave)",
    re.IGNORECASE,
)

# Sensor de glucosa CONTINUO (Freestyle Libre, Dexcom, MiniMed) NO es el
# pactivo "Glucosa" — es DISPOSITIVO médico. Caso medido 2026-06-08:
# "DISPOSITIVO QUE MIDE LA GLUCOSA DE FORMA CONTINUA" → Glucosa (FP).
VETO_GLUCOSA_SENSOR = re.compile(
    r"\b(?:sensor\s+(?:de\s+)?glucosa|glucosa\s+(?:de\s+forma\s+)?continua|"
    r"medidor\s+de\s+glucosa|freestyle\s+libre|dexcom|minimed|"
    r"dispositivo\s+(?:que\s+mide|para\s+medir)\s+(?:la\s+)?glucosa|"
    r"monitoreo\s+continuo\s+de\s+glucosa|cgm\b)",
    re.IGNORECASE,
)

# 'Glicerina': sobre-asignada vía regla_diccionario a productos NO médicos
# (manómetros industriales, dispensadores Ecolab, jabones líquidos comerciales,
# DW-40). Criterio Carolina: solo glicerina/jabón médico. Verificado contra TPs
# para NO romper 'BASE JABÓN GLICERINA' y similares (no usan estas palabras).
# Glicerina NO médica: industrial (manómetros, DW-40, Ecolab) + jabón/cosmético.
# Fusión validada 2026-06-11: "jabón glicerina" es DESCARTE (29/34 descarte; los
# de interés eran jabón de limpieza institucional mal aprobado). La Glicerina
# farmacéutica real (pura/supositorios) no usa estas palabras → 0 FN real.
VETO_GLICERINA_NO_MEDICA = re.compile(
    r"\b(?:manometro|manómetro|dw-?40|anticorrosivo|ecolab|"
    r"jab[oó]n|industrial|champ[uú]|tinta|cuero|barniz|cosmetic[oa]|perfum[eo]?)\b",
    re.IGNORECASE,
)

# Antibióticos en FORMATO NO-MEDICAMENTO: tests, tiras reactivas, kits de
# susceptibilidad, antibiograma, cinta epsilométrica, cemento óseo dental.
# Aplica cuando el match identifica un antibiótico (lista_ANTIBIOTICOS) y la
# glosa trae señales claras de que NO es el fármaco. Generaliza los casos de
# Gentamicina (cemento óseo), Vancomicina (tiras E-test), y futuros.
VETO_ANTIBIOT_NO_MEDICA = re.compile(
    r"\b(?:tiras?|test|reactiv[oa]s?|epsilom\w+|e[\s\-]?test|"
    r"medidora|antibiograma|disco\s*de\s*susceptibilidad|"
    r"sensi\s*discos?|senci\s*discos?|"
    r"cemento\s*(?:[oóáa]seo)?|"
    r"kit\s+(?:de\s+|\d+\s+)?(?:tira|prueba|epsilom|test|sensi))\b",
    re.IGNORECASE,
)
# Lista pragmática de antibióticos del catálogo activo (se compara normalizado).
ANTIBIOTICOS = {
    "gentamicina", "vancomicina", "amikacina", "cefadroxilo",
    "piperacilina-tazobactam", "ampicilina", "ciprofloxacino",
    "ceftriaxona", "cefotaxima", "ceftazidima", "meropenem",
    "imipenem", "ertapenem", "clindamicina", "metronidazol",
    "azitromicina", "claritromicina", "eritromicina",
    "tetraciclina", "doxiciclina", "linezolid", "linezolida",
    "tobramicina", "kanamicina", "estreptomicina",
    "trimetoprima", "sulfametoxazol", "nitrofurantoina",
    "rifampicina", "isoniazida", "etambutol",
}

# Excipientes: lo que viene tras "Excip:" NO es el principio activo (es relleno:
# lactosa, hidróxido de aluminio, estearato de magnesio...). Matchear ahí causaba
# 'Fexofenadina ... Excip: ... aluminio ... magnesio' → 'Aluminio-Magnesio'.
_RE_EXCIPIENTES = re.compile(r"\bexcip\w*\s*[:.\-]", re.IGNORECASE)
# Vasoconstrictor ≈ epinefrina en anestésicos locales: habilita el pactivo
# COMBINADO (Mepivacaina-Epinefrina, Articaina-Epinefrina). Pero "SIN
# vasoconstrictor" es lo contrario → primero se elimina la negación.
_RE_SIN_VASO = re.compile(r"sin\s+(vaso\s*constrictor|epinefrina|adrenalina)", re.IGNORECASE)
_RE_CON_VASO = re.compile(r"(con\s+)?vaso\s*constrictor", re.IGNORECASE)


def _texto_para_match(descripcion: str) -> str:
    """Prepara la descripción SOLO para match_combinacion/match_diccionario:
    - corta la sección de excipientes (no es el principio activo);
    - normaliza 'con vasoconstrictor' → 'epinefrina' (habilita el combinado),
      respetando 'sin vasoconstrictor' (que NO debe armar el combinado)."""
    if not descripcion:
        return descripcion
    t = descripcion
    m = _RE_EXCIPIENTES.search(t)
    if m:
        t = t[:m.start()]
    t = _RE_SIN_VASO.sub(" ", t)        # "sin vasoconstrictor" → nada (anestésico simple)
    t = _RE_CON_VASO.sub(" epinefrina ", t)  # "con vasoconstrictor" → epinefrina (combinado)
    return t


@dataclass
class Resultado:
    interes: Optional[int]
    pactivo: Optional[str]
    composicion: Optional[str]
    presentacion: Optional[str]
    confianza: float
    metodo: str  # cruce_base|descarte_item|historico|regla_diccionario|conflicto_regla_modelo|modelo_descarte|modelo_pactivo|claude
    razon: str
    pactivo_propuesto: Optional[str] = None  # pactivo nuevo, fuera de la lista
    costo_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cache_write: int = 0
    # Trazabilidad: nombre del veto que disparó (descarte duro o anulación de
    # rama). None si ningún veto intervino. Lo escribe escritor → BD.
    veto_aplicado: Optional[str] = None


# ============================================================================
# VETOS DINÁMICOS — cache en memoria + fallback hardcoded
# ============================================================================
# `_VETOS_CACHE`: dict[aplica_a] -> list[(nombre, regex, pactivo_filtro, razon)]
# Si None, no se cargó aún o falló BD; se usa el fallback hardcoded de abajo.
_VETOS_CACHE: "dict | None" = None


def recargar_vetos_dinamicos() -> None:
    """Recarga la cache de vetos desde BD. Llamar al iniciar el worker y
    cuando cambie la versión (ver `vetos_dinamicos.version()` en worker.py)."""
    global _VETOS_CACHE
    _VETOS_CACHE = vetos_dinamicos.cargar_vetos()


def _vetos_para_rama(rama: str, fallback: list) -> list:
    """Devuelve la lista de vetos para una rama. Prefiere BD; si la cache es
    None (BD falló o no cargada), devuelve el fallback hardcoded."""
    if _VETOS_CACHE is None:
        return fallback
    return _VETOS_CACHE.get(rama, [])


def _vetos_fallback_inicio() -> list:
    """Fallback hardcoded de los vetos de inicio_cascada — usar si BD cae.
    Formato: [(nombre, regex, pactivo_filtro=None, razon), ...] igual que
    el formato que devuelve `vetos_dinamicos.cargar_vetos()`."""
    return [
        ("sensidiscos", VETO_SENSIDISCOS, None,
         "Sensidiscos (discos de antibiograma) — microbiología, no fármaco."),
        ("stent_y_tiras", VETO_STENT_Y_TIRAS, None,
         "Stent o tira epsilométrica — insumo quirúrgico/lab, no fármaco."),
        ("lab_no_farma", VETO_LAB_NO_FARMA, None,
         "Determinaciones moleculares / MGIT / kit diagnóstico — lab, no fármaco."),
        ("ostomia", VETO_OSTOMIA, None,
         "Bolsa de ostomía — insumo de ostomía, no fármaco."),
        ("traquetubo", VETO_TRAQUETUBO, None,
         "Traquetubo / tubo endotraqueal / cánula traqueal — instrumental."),
        ("agua_oxigenada", VETO_AGUA_OXIGENADA, None,
         "Agua oxigenada / peróxido de hidrógeno — no se clasifica."),
        ("test_schirmer", VETO_TEST_SCHIRMER, None,
         "Test de Schirmer — test oftalmológico, no fármaco."),
        ("insumos_puntuales", VETO_INSUMOS_PUNTUALES, None,
         "Insumo quirúrgico/endodóntico puntual — no fármaco."),
        ("reactivos_lab", VETO_REACTIVOS_LAB, None,
         "Reactivo de laboratorio (EDTA / tioglicolato / formol) — no fármaco."),
        ("no_farma_puntuales_2", VETO_NO_FARMA_PUNTUALES_2, None,
         "Insumo no farma (campo quirúrgico / microbrush / dental) — no fármaco."),
        ("cosmetico_no_farma", VETO_COSMETICO_NO_FARMA, None,
         "Cosmético (espuma de afeitar / bálsamo post / alcohol de quemar) — no fármaco."),
        ("glucosa_sensor", VETO_GLUCOSA_SENSOR, None,
         "Sensor / dispositivo de glucosa continua — no es el pactivo Glucosa."),
    ]


def _fallback_por_rama() -> dict:
    """Fallback hardcoded de vetos POR RAMA — se usa SOLO si la BD de vetos no
    cargó (_VETOS_CACHE is None). La fuente normal es la BD
    (`clasificador_ia_reglas` tipo='veto'), editable desde /reglas. Espeja las
    constantes que las ramas aplicaban hardcoded, para que una caída de BD no
    deje a las ramas sin protección."""
    cinta = ("cinta_no_medica", VETO_CINTA_NO_MEDICA, "Cinta Adhesiva Médica",
             "Cinta de oficina/ferretería/impresora — no es Cinta Adhesiva Médica.")
    aguja = ("aguja_hipodermica_no_insulina", VETO_AGUJA_HIPODERMICA_NO_INSULINA,
             "Aguja de insulina", "Aguja hipodérmica/gripper — no es aguja de insulina.")
    lubri = ("lubricante_no_intimo", VETO_LUBRICANTE_NO_INTIMO, "Lubricante",
             "Lubricante industrial/instrumental — no es el íntimo.")
    glice = ("glicerina_no_medica", VETO_GLICERINA_NO_MEDICA, "Glicerina",
             "Glicerina industrial/jabón/cosmético — no farma.")
    return {"modelo_pactivo": [cinta, aguja], "modelo_marcas": [cinta, aguja],
            "claude": [], "regla_diccionario": [lubri, glice]}


_FALLBACK_POR_RAMA = _fallback_por_rama()


def _veto_dinamico_dispara(rama: str, pactivo_pred: "str | None", descripcion: str):
    """¿Algún veto dinámico de `rama` veta esta predicción? Evalúa `pactivo_filtro`
    (si está seteado, el veto solo dispara cuando el pactivo predicho coincide) y
    el regex contra la descripción. Devuelve (nombre, razon) o None.

    Fuente: BD (vetos con `aplica_a` que incluye la rama). Fallback hardcoded por
    rama si la BD no cargó. Cierra los huecos H2/H4/H5: las ramas (incl. claude)
    ahora aplican los vetos de la tabla y respetan pactivo_filtro."""
    for nombre, regex, pfiltro, razon in _vetos_para_rama(rama, _FALLBACK_POR_RAMA.get(rama, [])):
        if pfiltro and normalizar(pfiltro) != normalizar(pactivo_pred or ""):
            continue
        if regex.search(descripcion or ""):
            return nombre, razon
    return None


def clasificar_fila(
    tabla: str,
    fila: dict,
    taxonomia: Taxonomia,
    pactivos_norm: dict,
    descartes: "Optional[dict]" = None,
    cruce: "Optional[dict]" = None,
    combinaciones: "Optional[list]" = None,
    modelo_descarte=None,
    ejemplos: str = "",
    indice_inverso: "Optional[dict]" = None,
    modelo_pactivo=None,
    marcas_texto: str = "",
    modelo_marcas=None,
    modelo_adjunto=None,
) -> Resultado:
    """Clasifica y aplica el VALIDADOR FINAL de composición: cualquier rama de la
    cascada (cruce verbatim, regla, modelo, Claude libre) puede dejar una comp que
    NO existe para el pactivo. `preclasificador.canonizar_comp` la confirma contra
    el catálogo del pactivo (corrige decimal 7.5↔7,5; manda a 'Sin cla' lo que no
    existe, p.ej. un volumen del envase). Punto único — vale para TODAS las ramas.

    `marcas_texto` (opcional) llega solo a Claude como bloque cacheable de
    `marcas → pactivo` inequívocas del catálogo activo (ver `marcas.cargar_marcas_para_prompt`)."""
    ctx: dict = {}  # trazabilidad: las ramas que anulan por veto escriben aquí
    # Preparación por FUENTE (fuentes.py): en cotizaciones quita el sufijo UNSPSC
    # que el scraper pega a la glosa. Para compra_agil/Licitaciones_diarias
    # devuelve la misma fila, sin cambios. Es una copia: el llamador conserva la
    # fila cruda (escritor registra lo que ve la persona).
    fila = fuentes.preparar_fila(tabla, fila)
    r = _clasificar_fila_impl(
        tabla, fila, taxonomia, pactivos_norm, descartes, cruce, combinaciones,
        modelo_descarte, ejemplos, indice_inverso, modelo_pactivo, marcas_texto,
        modelo_marcas, ctx, modelo_adjunto,
    )
    # FINAL GUARD del PACTIVO: una rama puede haber dejado un pactivo que ya
    # NO está en el catálogo activo (cliente desactivado, decisión de negocio).
    # Caso medido 2026-06-02: 'Polividona Yodada', 'Yodo', 'Yodados', 'Yodo-
    # Potasio' siguen saliendo aunque ya no están en pactivos_norm — vía Claude
    # (no validaba) y vía regla_diccionario con combinaciones antiguas. Las
    # ramas cruce_base, historico y modelo_pactivo YA validan en su propio
    # cuerpo; este guard cierra las restantes. Anular y bajar a descarte; la
    # cola humana lo procesa como FN si corresponde.
    #
    # EXCEPCIÓN meta-pactivo (regresión medida 2026-06-23): 'Adjunto' SÍ está en
    # el catálogo activo (taxonomia.pactivos) pero se excluye del índice matchable
    # a propósito (PACTIVOS_NO_MATCH_DIRECTO) para que la palabra "adjunto" en una
    # glosa NO dispare el pactivo vía regla_diccionario. El guard usaba pactivos_norm
    # y por eso MATABA todo 'Adjunto' que emitía Claude (semana 22-23 en adelante:
    # 0 emitidos, ~123/mes muertos). Adjunto es una clasificación de interés VÁLIDA
    # ("el detalle está en el anexo"); no debe morir aquí. Ver [[adjunto-fn-lever]].
    if (r.interes == 1 and r.pactivo
            and normalizar(r.pactivo) not in pactivos_norm
            and r.pactivo not in PACTIVOS_NO_MATCH_DIRECTO):
        r = Resultado(
            interes=0,
            pactivo=None,
            composicion=None,
            presentacion=None,
            confianza=r.confianza,
            metodo=f"{r.metodo}_pact_inactivo",
            razon=(f"Pactivo '{r.pactivo}' propuesto por {r.metodo} no está en "
                   f"el catálogo activo. " + (r.razon or "")),
        )
    if r.interes == 1 and r.pactivo:
        if r.composicion:
            r.composicion = preclasificador.canonizar_comp(
                taxonomia, tabla, r.pactivo, r.composicion
            )
        if r.presentacion:
            r.presentacion = preclasificador.canonizar_pres(
                taxonomia, tabla, r.pactivo, r.presentacion
            )
        # Fallback: si la comp quedó comodín ('Sin cla') — típico del histórico,
        # que devuelve la etiqueta humana verbatim — y la glosa SÍ trae la dosis,
        # recuperarla de la glosa validada per-pactivo (unit-aware). NO inventa
        # (solo si existe para el pactivo) y NO toca el pactivo.
        if normalizar(r.composicion or "").replace(" ", "") in ("", "sincla"):
            _txt = f"{fila.get('Titulo') or ''} {fila.get('Descripcion') or ''}".strip()
            _rec = preclasificador.recuperar_comp_de_glosa(taxonomia, tabla, r.pactivo, _txt)
            if _rec:
                r.composicion = _rec
        # Convención del árbol (hoy solo 'Aposito'): presentación única del árbol
        # oficial y tipo de la glosa en la comp. Va al final, sobre lo ya validado.
        r.composicion, r.presentacion = preclasificador.aplicar_convencion_arbol(
            taxonomia, tabla, r.pactivo, r.composicion, r.presentacion,
            fila.get("Descripcion"),
        )
    # Trazabilidad: si una rama (modelo_pactivo/marcas/regla) anuló su predicción
    # por un veto, registrarlo. Los vetos de inicio/jabón/claude ya vienen con
    # veto_aplicado seteado en su Resultado.
    if not r.veto_aplicado and ctx.get("veto"):
        r.veto_aplicado = ctx["veto"]
    return r


def _clasificar_fila_impl(
    tabla: str,
    fila: dict,
    taxonomia: Taxonomia,
    pactivos_norm: dict,
    descartes: "Optional[dict]" = None,
    cruce: "Optional[dict]" = None,
    combinaciones: "Optional[list]" = None,
    modelo_descarte=None,
    ejemplos: str = "",
    indice_inverso: "Optional[dict]" = None,
    modelo_pactivo=None,
    marcas_texto: str = "",
    modelo_marcas=None,
    ctx: "Optional[dict]" = None,
    modelo_adjunto=None,
) -> Resultado:
    descripcion = fila.get("Descripcion")
    # Glosa CRUDA si la fuente la limpió (cotizaciones: sin sufijo UNSPSC en
    # `Descripcion`). La usan las etapas donde el sufijo SUMA: el histórico propio
    # (guardado con sufijo) y modelo_descarte (el nombre UNSPSC es señal de rubro).
    # Las ramas que asignan pactivo usan la limpia. Ver fuentes.preparar_fila.
    # Para compra_agil/Licitaciones_diarias es la misma `Descripcion`.
    desc_cruda = fila.get("_desc_cruda") or descripcion
    titulo = fila.get("Titulo")
    vinculos = fila.get("VINCULOS")
    texto = f"{titulo or ''} {descripcion or ''}".strip()

    # Vetos duros por glosa — descartan ANTES de cualquier rama porque las
    # ramas baratas (cruce_base, regla_diccionario) matchearían el medicamento
    # o componente que viene EN el insumo y darían int=1 incorrecto.
    #
    # Vetos cargados desde la BD (clasificador_ia_reglas tipo='veto') vía
    # `vetos_dinamicos.cargar_vetos()`. Editables desde /reglas SIN deploy.
    # Fallback: si la BD falla, se usa la lista hardcoded (_vetos_fallback)
    # con los 13 vetos originales — clasificación nunca empeora por caída BD.
    # Ver [[huecos-estructurales]] para el principio.
    desc_o = descripcion or ""
    vetos_inicio = _vetos_para_rama("inicio_cascada", _vetos_fallback_inicio())
    for nombre, regex, _pfiltro, razon in vetos_inicio:
        if regex.search(desc_o):
            return Resultado(
                interes=0, pactivo=None, composicion=None, presentacion=None,
                confianza=0.97, metodo=f"veto_{nombre}", razon=razon,
                veto_aplicado=nombre,
            )
    # Jabón líquido: veto con EXCEPCIÓN. Si la glosa dice "jabón líquido" pero
    # también "alcohol gel", NO vetar (es jabón-alcohol = Alcohol Gel, válido).
    if VETO_JABON_NO_FARMA.search(desc_o) and not _JABON_EXCEPCION.search(desc_o):
        return Resultado(
            interes=0, pactivo=None, composicion=None, presentacion=None,
            confianza=0.97, metodo="veto_jabon_no_farma",
            razon="Jabón líquido / institucional / manos — no se clasifica.",
            veto_aplicado="jabon_no_farma",
        )

    # Cruce Base — descripción idéntica a una OC REAL del catálogo 0001_td_oc.Base.
    # Va PRIMERO: protege a un producto médico real de un descarte por rubro.
    # Valores VERBATIM (de OC reales, no se canonizan).
    hit = cruce_base.buscar(cruce, descripcion)
    if hit:
        pactivo_b, comp_b, pres_b = hit
        # Validar contra catálogo ACTIVO: el cruce devuelve VERBATIM lo que
        # estaba en una OC histórica, pero ese pactivo puede haber sido REMOVIDO
        # del catálogo (cliente desactivado, decisión de negocio). Caso medido
        # 2026-06-02: 'Medio de Contraste'/'Guante'/'Iohexol' siguen apareciendo
        # vía cruce aunque ya no están en pactivos_norm. Si no está en el
        # catálogo activo, descartamos el hit y la cascada sigue a las siguientes
        # ramas. Igual molde que en la rama 'historico'.
        if pactivo_b and normalizar(pactivo_b) in pactivos_norm:
            # VETO SUFIJO COMPUESTO en cruce_base — caso medido 2026-06-08:
            # "AMLODIPINO 10 MG; VALSARTAN 160 MG; HIDROCLOROTIAZIDA 12,5 MG"
            # matcheaba verbatim una OC histórica con pact='Valsartan-Amlodipino'
            # (doble) pero la glosa indica TRIPLE (HCT presente). Si el pact del
            # cruce es simple o doble pero la glosa tiene sufijo compuesto extra,
            # ignorar el cruce y dejar caer a otras ramas. Mismo molde que en los
            # modelos: el guion en el pactivo cuenta los componentes.
            n_componentes_pact = pactivo_b.count("-") + pactivo_b.count("+") + 1
            if n_componentes_pact < 3 and SUFIJO_COMPUESTO.search(descripcion or ""):
                pass  # ignora el hit, cae a las siguientes ramas
            else:
                return Resultado(
                    interes=1,
                    pactivo=pactivo_b,
                    composicion=comp_b,
                    presentacion=pres_b,
                    confianza=0.95,
                    metodo="cruce_base",
                    razon="Descripción idéntica a una OC real del catálogo Base.",
                )

    # Histórico — descripción idéntica ya clasificada por una persona. Un
    # DESCARTE del histórico con soporte bajo no se confía (ver buscar_en_historico).
    #
    # ORDEN (#4, medido 2026-06-23): el histórico va ANTES que descarte_item. Un
    # match EXACTO de descripción etiquetado por un humano es de mayor especificidad
    # que el descarte estadístico a nivel de RUBRO (descarte_item). Si esta glosa
    # exacta ya fue marcada interés por una persona, no debe morir porque su rubro
    # "siempre se descartó". Es estrictamente seguro: histórico=interés rescata;
    # histórico=descarte → mismo resultado que descarte_item; histórico=None →
    # descarte_item corre igual abajo. No agrega costo de Claude (es lookup en
    # memoria). Medido: cruce_base 0 FN, histórico 6, descarte_item 30 FN/30d —
    # de esos 30, 4 tenían match histórico-interés y este reorden los rescata.
    p = preclasificador.buscar_en_historico(tabla, desc_cruda, fila.get("id", 0))
    # Validar contra catálogo ACTIVO: el histórico puede devolver un pactivo que
    # ya fue REMOVIDO del catálogo (caso medido 2026-06-01: 'Guante' no está en
    # Base ni en el diccionario filtrado por clientes activos, pero el histórico
    # humano lo seguía propagando 7 veces/día). Si el pactivo histórico no está
    # en pactivos_norm, lo descartamos y la cascada sigue a las siguientes ramas.
    if p and p.interes == 1 and p.pactivo and normalizar(p.pactivo) not in pactivos_norm:
        p = None
    if p:
        # CONFLICTO REVISAR: histórico de soporte BAJO (1-2 votos) gana como
        # interés, pero el modelo_descarte entrenado está MUY seguro de descarte.
        # Caso real medido 2026-05-29: "GUIA ANGIOPLASTIA" → Jeringas (histórico
        # 1x, descarte 0.99) — el humano de 1 vez se equivocó. En vez de auto-
        # aprobar el interés ciego, se marca como "pactivo nuevo / revisar"
        # (naranja, homologado al concepto pactivo nuevo) para que el revisor lo
        # mire. NO se descarta automático — a veces el histórico acierta y el
        # modelo se equivoca (caso ACIDO FOLINICO → Leucovorina, sinónimos).
        if p.interes == 1 and p.pactivo and p.soporte <= 2:
            p_desc = descarte_modelo.prob_descarte(modelo_descarte, desc_cruda)
            if p_desc >= config.umbral_modelo_descarte:
                return Resultado(
                    interes=1,
                    pactivo=None,
                    composicion=None,
                    presentacion=None,
                    confianza=round(p_desc, 3),
                    metodo="historico",
                    razon=(
                        f"CONFLICTO REVISAR: histórico ({p.soporte}x) sugiere "
                        f"'{p.pactivo}', pero el modelo de descarte está muy "
                        f"seguro de DESCARTE ({p_desc:.2f}). Revisar."
                    ),
                    pactivo_propuesto=p.pactivo,
                )
        return Resultado(
            interes=p.interes,
            pactivo=p.pactivo,
            composicion=p.composicion,
            presentacion=p.presentacion,
            confianza=p.confianza,
            metodo="historico",
            razon=f"Descripción idéntica ya clasificada por una persona ({p.soporte}x).",
        )

    # MODELO ADJUNTO (2026-07-23) — capa TEMPRANA, tras historico y ANTES de
    # descarte_item/modelo_descarte. Clasificador binario '¿es Adjunto?' (el
    # detalle del producto está en el anexo de la licitación). Con umbral ALTO
    # (config.umbral_adjunto ≈ 0.864 → 97% precisión / 65% recall en CV) asigna
    # Adjunto sólo cuando está muy seguro. Va aquí a propósito: RESUELVE EL HUECO B
    # (los Adjunto que morían en descarte_item/modelo_descarte antes de llegar a
    # Claude). Verificado 2026-07-23: el 97% de los Adjunto-verdaderos llegan a
    # este punto (sólo 3% los resuelve antes historico/cruce, que son más
    # autoritativos y deben ganar). Si el modelo NO está seguro, no hace nada y la
    # cascada sigue: Claude queda como backstop recall-first. Ver [[adjunto-fn-lever]].
    if modelo_adjunto is not None and fuentes.usa_modelo_adjunto(tabla):
        p_adj = madj.prob_adjunto(modelo_adjunto, titulo or "", descripcion or "")
        if p_adj >= config.umbral_adjunto:
            return Resultado(
                interes=1,
                pactivo="Adjunto",
                composicion=None,
                presentacion=None,
                confianza=round(p_adj, 3),
                metodo="modelo_adjunto",
                razon=(f"Modelo de Adjunto (prob {p_adj:.2f} ≥ "
                       f"{config.umbral_adjunto}): el detalle está en el anexo."),
            )

    # Descarte por rubro — Item (compra_agil) / Cod_Onu (Licitaciones_diarias):
    # rubro que el histórico humano descartó SIEMPRE (>= N vistas, 0 de interés).
    # Va DESPUÉS de cruce_base e histórico (match exacto): solo descarta cuando no
    # hubo precedente exacto que lo rescate (ver nota de orden #4 arriba).
    rubros = (descartes or {}).get(tabla)
    if rubros:
        cod = (fila.get(COLUMNA_RUBRO[tabla]) or "").strip()
        if cod and cod in rubros:
            # CAMINO 2 (#4b): coherencia descripción↔rubro. Si la glosa es SOLO
            # una referencia a anexo (sin producto) y el título es médico/farma,
            # el rubro pudo ser mal asignado → no descartar, seguir a Claude.
            if _glosa_solo_referencia(descripcion) and _TITULO_MEDICO.search(titulo or ""):
                pass  # deja caer a las siguientes ramas (regla/modelo/Claude)
            else:
                return Resultado(
                    interes=0,
                    pactivo=None,
                    composicion=None,
                    presentacion=None,
                    confianza=0.97,
                    metodo="descarte_item",
                    razon=(
                        "Rubro que el histórico descartó siempre "
                        f"(>= {config.descarte_item_min_vistas} veces)."
                    ),
                )

    # Reglas — pactivo inequívoco. Primero un pactivo COMBINADO del catálogo
    # (todos sus componentes en la descripción, sin importar el orden — el orden
    # lo fija el diccionario central); si no, el nombre simple de un pactivo.
    # comp/pres se leen de la GLOSA; el histórico de ese pactivo es el respaldo.
    # IMPORTANTE: tanto match_combinacion como match_diccionario van SOLO sobre
    # la DESCRIPCIÓN del ítem, NO sobre el título del tender. Razón medida en
    # producción 2026-05-26: un tender llamado "BEVACIZUMAB" contiene un ítem
    # cuya descripción es "MAG. POLIDOCANOL 1% AMPOLLA". Si leemos título +
    # descripción, regla_diccionario matchea "Bevacizumab" del título y asigna
    # mal el pactivo. El título es el paraguas del tender (puede listar varios
    # fármacos); la descripción identifica el ÍTEM real.
    desc_match = _texto_para_match(descripcion or "")
    pactivo = reglas.match_combinacion(desc_match, combinaciones or [])
    por_combinacion = pactivo is not None
    if not pactivo:
        pactivo = reglas.match_diccionario(desc_match, pactivos_norm)
    # Vetos puntuales: el match identificó un pactivo medible pero la glosa trae
    # señales claras de que es un PRODUCTO NO médico con ese nombre. Anular el
    # pactivo y dejar que la cascada siga (modelo_descarte → Claude). Igual
    # molde que VETO_CINTA_NO_MEDICA en la rama modelo_pactivo.
    if pactivo:
        pact_n = normalizar(pactivo)
        desc_lower = (descripcion or "")
        # Vetos dinámicos de la rama regla_diccionario (BD: glicerina,
        # lubricante, bicarbonato; editables en /reglas). Evalúa pactivo_filtro.
        # Antes glicerina/lubricante eran hardcode; ahora editables sin deploy.
        if (_vr := _veto_dinamico_dispara("regla_diccionario", pactivo, desc_lower)):
            if ctx is not None: ctx["veto"] = _vr[0]
            pactivo = None
        # Antibióticos NO-medicamento: usa membership del SET ANTIBIOTICOS — no
        # mapea a un pactivo_filtro único, se mantiene hardcoded a propósito.
        elif pact_n in ANTIBIOTICOS and VETO_ANTIBIOT_NO_MEDICA.search(desc_lower):
            pactivo = None
        # VETO SUFIJO COMPUESTO en regla_diccionario — caso medido 2026-06-08:
        # "EMPAGLIFOZINA 10 MG/ METFORMINA 1000 MG" matcheaba SIMPLE "Metformina"
        # (porque match_combinacion fallaba con el typo 'Empaglifozina'). Si el
        # match es SIMPLE (no combinado) y la glosa tiene sufijos/dosis duales
        # típicos de compuesto, no confiar — dejar caer a Claude que con regla
        # 270 arma el compuesto. Idem caso "Adapaleno + peróxido benzoilo",
        # "TIBENOSIDO/LIDOCAINA". Solo aplica si match es SIMPLE — los
        # combinados ya son compuestos.
        elif (pactivo and not por_combinacion
              and "-" not in pactivo and "+" not in pactivo
              and SUFIJO_COMPUESTO.search(desc_lower)):
            pactivo = None
    if pactivo:
        # VETO del modelo entrenado sobre el match SIMPLE de diccionario.
        # match_diccionario hace un match de texto contra un catálogo que
        # incluye pactivos NO médicos ("Servicio de Aseo", "Cocina",
        # "Electrodo") — es la señal de interés más débil de la cascada. Si el
        # clasificador de descarte (entrenado con ~1M de decisiones humanas)
        # está MUY seguro de que la fila es descarte, la regla matcheó ruido y
        # gana el modelo. NO se aplica al match COMBINADO (señal fuerte: todos
        # los componentes de un pactivo real del catálogo presentes en la
        # glosa). El resultado lleva método propio para poder auditar el choque.
        if not por_combinacion:
            p_desc = descarte_modelo.prob_descarte(modelo_descarte, desc_cruda)
            if p_desc >= config.umbral_modelo_descarte:
                return Resultado(
                    interes=0,
                    pactivo=None,
                    composicion=None,
                    presentacion=None,
                    confianza=round(p_desc, 3),
                    metodo="conflicto_regla_modelo",
                    razon=(
                        f"La regla matcheó '{pactivo}', pero el clasificador "
                        f"de descarte entrenado lo descarta "
                        f"(probabilidad {p_desc:.2f})."
                    ),
                )
        comp_g, pres_g = taxonomia.extraer_de_glosa(texto, pactivo)
        # De TODAS las (comp,pres) que existen para este pactivo en el histórico
        # humano, la que mejor encaja con esta descripción. Convierte comp/pres
        # de texto libre a opción dentro de la lista finita REAL del fármaco.
        comp_o, pres_o = preclasificador.elegir_comp_pres_por_descripcion(
            tabla, pactivo, descripcion
        )
        comp_h, pres_h = preclasificador.comp_pres_por_pactivo(tabla, pactivo)
        comp = comp_g or comp_o or comp_h
        pres = pres_g or pres_o or pres_h
        detalle = "combinado" if por_combinacion else "diccionario"
        return Resultado(
            interes=1,
            pactivo=pactivo,
            composicion=comp,
            presentacion=pres,
            confianza=0.90,
            metodo="regla_diccionario",
            razon=f"Pactivo '{pactivo}' ({detalle}); comp/pres de la glosa o histórico.",
        )

    # Descarte aprendido — última red barata antes de Claude. El clasificador
    # entrenado (modelo_descarte.joblib) ya vio que ninguna etapa de interés
    # reclamó esta fila; si está MUY seguro de que es descarte, se resuelve sin
    # gastar una llamada. Se aplica sobre la DESCRIPCIÓN (el texto con que se
    # entrenó). El cruce Base corrió primero — un producto real ya está a salvo.
    p_desc = descarte_modelo.prob_descarte(modelo_descarte, desc_cruda)
    if p_desc >= config.umbral_modelo_descarte:
        return Resultado(
            interes=0,
            pactivo=None,
            composicion=None,
            presentacion=None,
            confianza=round(p_desc, 3),
            metodo="modelo_descarte",
            razon=f"Clasificador de descarte entrenado (probabilidad {p_desc:.2f}).",
        )

    # Modelo de pactivo APRENDIDO — antes de Claude, una red más barata. El
    # clasificador multiclase entrenado con ~1.6K pactivos y las glosas
    # históricas de las 4 fuentes captura los casos donde la glosa cambia de
    # forma pero comparte componentes léxicos (lo que hoy iba a Claude).
    # Si está MUY seguro, asigna pactivo + (comp,pres) desde el histórico real
    # del pactivo; si no llega al umbral, la fila sigue a Claude.
    pact_pred, conf = mp.predecir(modelo_pactivo, descripcion)
    umbral_mp = fuentes.umbral_modelo_pactivo(tabla, config.umbral_modelo_pactivo)
    # Si el modelo predice un meta-pactivo (Adjunto), lo ignoramos: su
    # asignación es contextual y solo Claude la decide. Igualmente si la
    # clase predicha no está en el catálogo activo de hoy (cliente desactivó).
    if (pact_pred and conf >= umbral_mp
            and normalizar(pact_pred) not in {normalizar(p) for p in PACTIVOS_NO_MATCH_DIRECTO}
            and normalizar(pact_pred) in pactivos_norm):
        # Veto puntual: el modelo sobre-asigna 'Cinta Adhesiva Médica' a cintas
        # de oficina/ferretería/embalaje. Si la glosa trae esas señales, se deja
        # que la cascada siga (modelo_descarte → Claude con la regla restrictiva).
        # Vetos dinámicos de la rama modelo_pactivo (BD, editables en /reglas;
        # fallback hardcoded). Evalúa pactivo_filtro: cinta no-médica, aguja
        # no-insulina (regla solo-insulina id=1388), cinta transparente, etc.
        # Si dispara → se anula la predicción y la cascada sigue
        # (modelo_descarte → Claude). Antes esto era hardcode cinta/aguja.
        if (_vp := _veto_dinamico_dispara("modelo_pactivo", pact_pred, descripcion or "")):
            if ctx is not None: ctx["veto"] = _vp[0]
            pact_pred = None
        # Veto SUFIJO COMPUESTO: si el modelo predice un pactivo SIMPLE (sin
        # guión) pero la glosa indica compuesto (D, Plus, HCT, dosis dual X/Y),
        # no confiar — Claude con la regla 270 arma el compuesto. Mismo molde
        # que en modelo_marcas. Caso medido 2026-06-05 con 'Acerdil D'.
        elif (pact_pred and "-" not in pact_pred and "+" not in pact_pred
              and SUFIJO_COMPUESTO.search(descripcion or "")):
            pact_pred = None
    if (pact_pred and conf >= umbral_mp
            and normalizar(pact_pred) not in {normalizar(p) for p in PACTIVOS_NO_MATCH_DIRECTO}
            and normalizar(pact_pred) in pactivos_norm):
        comp_g, pres_g = taxonomia.extraer_de_glosa(texto, pact_pred)
        comp_o, pres_o = preclasificador.elegir_comp_pres_por_descripcion(
            tabla, pact_pred, descripcion
        )
        comp_h, pres_h = preclasificador.comp_pres_por_pactivo(tabla, pact_pred)
        return Resultado(
            interes=1,
            pactivo=pact_pred,
            composicion=comp_g or comp_o or comp_h,
            presentacion=pres_g or pres_o or pres_h,
            confianza=round(conf, 3),
            metodo="modelo_pactivo",
            razon=f"Clasificador de pactivo entrenado (probabilidad {conf:.2f}).",
        )

    # Modelo de MARCAS por contexto (R2 Etapa 2 — 2026-06-05). Complementa al
    # modelo_pactivo: entrenado SOLO con glosas donde el pactivo no aparece
    # literal y se infiere de la marca + título + vínculos. Capa específica
    # para marcas comerciales (Acerdil, Eutirox, Micardis, Cardioplus, etc.).
    # Dos umbrales: alto → asignación normal verde; bajo → "posiblemente de
    # interés" (amarillo) que el revisor debe completar antes de aprobar.
    if modelo_marcas is not None:
        pact_m, conf_m = mm.predecir(modelo_marcas, titulo or "", descripcion or "", vinculos or "")
        if (pact_m
                and normalizar(pact_m) not in {normalizar(p) for p in PACTIVOS_NO_MATCH_DIRECTO}
                and normalizar(pact_m) in pactivos_norm):
            # Vetos dinámicos de la rama modelo_marcas (BD; cinta no-médica,
            # aguja no-insulina, cinta transparente, etc.). Evalúa pactivo_filtro.
            # Mismo conjunto que modelo_pactivo. Antes era hardcode cinta/aguja.
            if (_vm := _veto_dinamico_dispara("modelo_marcas", pact_m, descripcion or "")):
                if ctx is not None: ctx["veto"] = _vm[0]
                pact_m = None
            # 'Alargador Venoso' o 'Alargador Arterial' con glosa de CATETER —
            # son catéteres, no alargadores. Caso medido 2026-06-08: 5 FP
            # "CATETER UMBILICAL VENOSO" → Alargador Venoso (modelo_marcas).
            # Catéter NO se clasifica en Pharmatender (regla 637).
            elif (normalizar(pact_m) in (normalizar("Alargador Venoso"),
                                          normalizar("Alargador Arterial"))
                  and re.search(r"\bcat[eé]ter\b", descripcion or "", re.IGNORECASE)):
                pact_m = None
            # Veto SUFIJO COMPUESTO: si el modelo predice un pactivo SIMPLE
            # (sin guión) pero la glosa indica compuesto (D, Plus, HCT, dosis
            # dual X/Y), no confiar — Claude con la regla 270 arma el compuesto.
            elif (pact_m and "-" not in pact_m and "+" not in pact_m
                  and SUFIJO_COMPUESTO.search(descripcion or "")):
                pact_m = None
        if (pact_m
                and normalizar(pact_m) not in {normalizar(p) for p in PACTIVOS_NO_MATCH_DIRECTO}
                and normalizar(pact_m) in pactivos_norm):
            if conf_m >= config.umbral_marcas_alto:
                # Verde — asignación normal
                comp_o, pres_o = preclasificador.elegir_comp_pres_por_descripcion(
                    tabla, pact_m, descripcion
                )
                comp_h, pres_h = preclasificador.comp_pres_por_pactivo(tabla, pact_m)
                return Resultado(
                    interes=1,
                    pactivo=pact_m,
                    composicion=comp_o or comp_h,
                    presentacion=pres_o or pres_h,
                    confianza=round(conf_m, 3),
                    metodo="modelo_marcas",
                    razon=f"Clasificador de marcas/contexto (probabilidad {conf_m:.2f}).",
                )
            if conf_m >= config.umbral_marcas_bajo:
                # Amarillo — "posiblemente de interés". El revisor debe
                # completar pact+comp+pres (regla de oro lo obliga). El
                # método '_posible' lo distingue en el filtro del panel.
                return Resultado(
                    interes=1,
                    pactivo=pact_m,
                    composicion=None,
                    presentacion=None,
                    confianza=round(conf_m, 3),
                    metodo="modelo_marcas_posible",
                    razon=(f"Sugerencia por contexto (probabilidad {conf_m:.2f}) — "
                           f"REVISAR antes de aprobar."),
                )

    # Claude — texto libre. Su salida se ajusta con snap al valor del catálogo.
    # Top-K pactivos cuyas palabras aparecen en la descripción → PISTA para
    # Claude (no acota el catálogo, solo lo guía). Si el índice no se cargó o
    # config.top_k_pactivos=0, va sin pista (comportamiento original).
    candidatos = (
        reglas.candidatos_top_k(descripcion, indice_inverso, k=config.top_k_pactivos)
        if indice_inverso and config.top_k_pactivos > 0 else []
    )
    c, uso = cc.clasificar(
        descripcion or "", titulo or "", vinculos or "", taxonomia, ejemplos,
        candidatos=candidatos, marcas_texto=marcas_texto,
    )
    # VETO en la rama claude (cierra H5: antes claude NO pasaba por ningún veto,
    # y es la rama que más FP genera). Aplica los vetos tipo='veto' cuyo
    # `aplica_a` incluye 'claude' (editables desde /reglas), respetando
    # `pactivo_filtro`. Si dispara → descarte, conservando el costo ya incurrido
    # de la llamada a Claude.
    if c.interes == 1 and c.pactivo:
        _v = _veto_dinamico_dispara("claude", c.pactivo, descripcion or "")
        if _v:
            return Resultado(
                interes=0, pactivo=None, composicion=None, presentacion=None,
                confianza=float(c.confianza), metodo=f"veto_{_v[0]}", razon=_v[1],
                veto_aplicado=_v[0],
                costo_usd=uso.costo_usd, tokens_in=uso.tokens_in,
                tokens_out=uso.tokens_out, cache_read=uso.cache_read,
                cache_write=uso.cache_write,
            )
    comp, pres = c.composicion, c.presentacion
    if c.interes == 1:
        # Una vez que Claude propone un pactivo, sus comp/pres dejan de ser
        # texto libre: existen, para ese fármaco, opciones REALES en el
        # histórico humano. Preferimos la opción que más encaja con la
        # descripción (medido: comp 31% / pres 15% con generación libre, vs
        # ~85% / ~95% del histórico). Si ninguna opción matchea el texto o el
        # pactivo es NUEVO (sin histórico), se cae al texto de Claude + snap.
        comp_o, pres_o = preclasificador.elegir_comp_pres_por_descripcion(
            tabla, c.pactivo, descripcion
        )
        if comp_o:
            comp = comp_o
        if pres_o:
            pres = pres_o
        comp, pres = taxonomia.snap(c.pactivo, comp, pres)
    return Resultado(
        interes=c.interes,
        pactivo=c.pactivo,
        composicion=comp,
        presentacion=pres,
        confianza=float(c.confianza),
        metodo="claude",
        razon=c.razon,
        pactivo_propuesto=c.pactivo_propuesto if c.pactivo_fuera_de_lista else None,
        costo_usd=uso.costo_usd,
        tokens_in=uso.tokens_in,
        tokens_out=uso.tokens_out,
        cache_read=uso.cache_read,
        cache_write=uso.cache_write,
    )
