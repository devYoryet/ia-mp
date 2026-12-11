"""Convención del árbol para apósito (preclasificador.aplicar_convencion_arbol).

Correr:  python3 -m pytest tests/ -q   (no toca la BD ni la API)"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import preclasificador as pc  # noqa: E402

TIPOS = {"Con Alginato", "Con Plata", "Con Antimicrobiano", "Hidrocoloides", "Hidrogel", "Transparente"}
TAX = SimpleNamespace(
    comp_por_pactivo={"aposito": set(TIPOS), "paracetamol": {"500mg"}},
    pres_por_pactivo={"aposito": {"Sin Clas"}, "paracetamol": {"Comprimido"}},
)


def conv(comp, pres, glosa, pactivo="Aposito"):
    return pc.aplicar_convencion_arbol(TAX, "compra_agil", pactivo, comp, pres, glosa)


def test_pres_aposito_va_a_la_unica_del_arbol():
    for pres in ("Aposito", "Sin cla", None, "", "Parche", "Sin Clas"):
        assert conv("Sin cla", pres, "APOSITO GASA 10X10")[1] == "Sin Clas"


def test_comp_tipo_de_la_glosa():
    casos = {
        "APOSITO ALGINATO DE CALCIO 10 X 10 EN LAMINAS": "Con Alginato",
        "APOSITO AQUACEL AG EXTRA 10*10 CM": "Con Plata",
        "Urgotul ag/silver antibacteriano 10cm x 12cm": "Con Plata",
        "APOSITO DE RINGER + PHMB, LAMINA 10X10CM": "Con Antimicrobiano",
        "APOSITO GASA CUTIMED SORBACT 7*9 CMS": "Con Antimicrobiano",
        "CAJAS DUODERM 10X10 CMS (HIDROCOLOIDE FINO)": "Hidrocoloides",
        "Hidrogel amorfo 15 g": "Hidrogel",
        "20 PARCHES TEGADERM FILM.": "Transparente",
        "Apósito transparente 6 x 7 caja 50 unidades": "Transparente",
        "APOSITO ADHESIVO TRANSPARENTE CHG 8,5 X 11,5CM": "Transparente",
        "Película protectora estéril": "Transparente",
    }
    for glosa, esperado in casos.items():
        for comodin in ("Sin cla", "Sin Clas", "", None):
            assert conv(comodin, "Aposito", glosa)[0] == esperado, (glosa, comodin)


def test_no_elige_si_la_glosa_nombra_dos_tipos_o_ninguno():
    assert conv("Sin cla", None, "APOSITO ALGINATO CON PLATA 10X10")[0] == "Sin cla"
    assert conv("Sin cla", None, "Hidrogel con plata 45 grs")[0] == "Sin cla"
    assert conv("Sin cla", None, "APOSITO GASA ESTERIL 10X10")[0] == "Sin cla"
    assert conv(None, None, "APOSITO ESPUMA 10X10")[0] is None


def test_no_cambia_un_tipo_ya_puesto():
    assert conv("Con Alginato", "Aposito", "APOSITO AQUACEL AG EXTRA")[0] == "Con Alginato"


def test_palabras_que_no_deben_disparar():
    # 'ag' solo como palabra; 'tegaderm'/'duoderm'/'clorhexidina' a secas no dan tipo
    for glosa in ("APOSITO PAGINA 10X10", "TEGADERM FOAM 10X10", "DUODERM GEL 15 G",
                  "APOSITO CON CLORHEXIDINA", "BAGUETTE", "APOSITO RINGER"):
        assert conv("Sin cla", None, glosa)[0] == "Sin cla", glosa


def test_otro_pactivo_pasa_intacto():
    assert conv("Sin cla", "Caja", "PARACETAMOL 500MG ALGINATO", pactivo="Paracetamol") == ("Sin cla", "Caja")
    assert conv(None, None, "x", pactivo=None) == (None, None)


def test_si_el_arbol_tiene_mas_de_una_pres_no_fuerza():
    tax2 = SimpleNamespace(comp_por_pactivo=TAX.comp_por_pactivo,
                           pres_por_pactivo={"aposito": {"Sin Clas", "Aposito"}})
    assert pc.aplicar_convencion_arbol(tax2, "compra_agil", "Aposito", "Sin cla", "Aposito", "gasa")[1] == "Aposito"
