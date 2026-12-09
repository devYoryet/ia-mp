"""Importaciones ALADI: normalización (calibrada contra prime), plan de cambios y frenos."""

from collections import Counter
from datetime import datetime

import pytest

import importaciones_aladi as ia

CABECERA = tuple(e for e, _, _, _ in ia.COLUMNAS)


def _fila_excel(**cambios):
    """Fila cruda del Excel (39 celdas, con Corr) a partir de la fila 1 real de sep-2026."""
    base = [230923, "Sin Razon Social", "Sin Rut-Sin Dv", "POLONIA", "REINO UNIDO", "AEREO", "AMSTERDAM",
            "AEROP.A.M.BENITEZ", datetime(2020, 5, 14), "MARTINAIR", "DOLAR USA", 1420.85, 0, 98, "Sin clasificar",
            1, "265677            ANTIVIRAL  ZIAGEN", "265677", "ZIAGEN", "ANTIVIRAL TABLET 300MG6X10~ PRINCIPIO",
            "Abacavir", 47.472, 3205.74254, 972, "ESTUCHE", "00000972.000000 ESTUCHE",
            "SE SOLICITARA REG.PREFERENCIAL", 1.300000092802202e+18, "Productos farmaceuticos", "04", 156647.52, 6,
            9398.85, "31548,81", 19, 152183.985, ".", 3299, 156.57]
    for col, v in cambios.items():
        base[ia.COLS_BD.index(col)] = v
    return tuple(base)


# --------------------------------------------------- formato calibrado con prime

@pytest.mark.parametrize("valor, esperado", [
    (1.300000092802202e+18, "1,3000000928e+18"),     # observacion4, fila Id 1 de prime
    (1.300000005e+18, "1,300000005e+18"),            # ceros finales fuera
    (1400000002730000, "1,4000000027e+15"),          # entero grande: también científico
    (146532018000, "1,46532018e+11"),
    (1400000006972024, "1,400000007e+15"),
    (89670.18, "89670,18"),                          # monto_impuesto_otro
    (360317.09, "360317,09"),
    (14202.880000000001, "14202,88"),                # ruido de float
    (1.0, "1"),
    (33, "33"),                                      # codigo_arancel_subgrupo
    (736091, "736091"),                              # codigo
])
def test_numero_en_columna_de_texto_queda_como_en_prime(valor, esperado):
    assert ia.a_texto(valor) == esperado


def test_texto_fuera_de_latin1_pasa_a_signo_de_pregunta():
    assert ia.a_texto("SUSPENSI�N") == "SUSPENSI?N"
    assert ia.a_texto("Ñandú – “ok”") == 'Ñandú - "ok"'
    assert ia.a_texto("  con espacios  ") == "  con espacios  "


@pytest.mark.parametrize("valor, esperado", [
    ("2,4", 2.4), ("1,2", 1.2), ("3.5", 3.5), (972, 972.0), (0, 0.0), (47.472, 47.472),
    ("S/Dato", None), ("25mg", None), ("Ampolla", None), ("", None), (None, None),
])
def test_numero(valor, esperado):
    assert ia.a_numero(valor) == esperado


def test_fecha():
    assert ia.a_fecha(datetime(2020, 5, 14, 0, 0, 0, 500)) == datetime(2020, 5, 14)
    assert ia.a_fecha("14-05-2020") == datetime(2020, 5, 14)
    assert ia.a_fecha("2020-05-14") == datetime(2020, 5, 14)
    assert ia.a_fecha("sin fecha") is None
    assert ia.a_fecha(None) is None


def test_normalizar_y_calidad():
    cal = ia.Calidad()
    datos = ia.normalizar(_fila_excel(Unidades="S/Dato", porcentaje_advalorem="2,4", codigo_arancel_subgrupo=4), cal)
    assert len(datos) == 38
    assert datos[ia.COLS_DATOS.index("Unidades")] is None
    assert datos[ia.COLS_DATOS.index("porcentaje_advalorem")] == 2.4
    assert datos[ia.COLS_DATOS.index("codigo_arancel_subgrupo")] == "4"
    assert datos[ia.COLS_DATOS.index("observacion4")] == "1,3000000928e+18"
    assert datos[ia.COLS_DATOS.index("Gravamen")] == 0.0 and isinstance(datos[ia.COLS_DATOS.index("Gravamen")], float)
    assert cal.texto_a_vacio["Unidades"] == 1 and cal.coma_a_numero["porcentaje_advalorem"] == 1


def test_huella_igual_a_la_fila_leida_desde_mysql():
    """MySQL devuelve DOUBLE como float: un entero del Excel debe dar la misma huella."""
    datos = ia.normalizar(_fila_excel())
    leida = tuple(float(v) if isinstance(v, float) else v for v in datos)
    assert ia.huella(datos) == ia.huella(leida)
    assert ia.huella(datos) != ia.huella(ia.normalizar(_fila_excel(p_activo_pht="Otro")))


# ------------------------------------------------------------- encabezados / nombre

def test_encabezados_ok_aunque_cambien_tildes_y_mayusculas():
    ia.validar_encabezados(tuple(c.upper().replace("í", "i") for c in CABECERA))


def test_encabezados_desordenados_se_rechazan():
    cab = list(CABECERA)
    cab[3], cab[4] = cab[4], cab[3]
    with pytest.raises(ia.ErrorCarga, match="columna 4"):
        ia.validar_encabezados(tuple(cab))


def test_columna_adicional_se_rechaza():
    with pytest.raises(ia.ErrorCarga, match="adicionales"):
        ia.validar_encabezados(CABECERA + ("Extra",))


@pytest.mark.parametrize("nombre, esperado", [
    ("Importaciones Aladi 29-30 2020-Sep 2026 v1.xlsx", "2026-09"),
    ("Importaciones Aladi 29-30 2020-Oct 2025 v1.xlsx", "2025-10"),
    ("Importaciones Aladi Septiembre 2026.xlsx", "2026-09"),
    ("aladi_2020-dic_2026.xlsx", "2026-12"),
    ("Importaciones Aladi.xlsx", None),
])
def test_mes_del_nombre(nombre, esperado):
    assert ia.mes_del_nombre(nombre) == esperado


def test_nombre_mes():
    assert ia.nombre_mes("2026-09") == "Septiembre 2026"


def test_ddl_trae_indice_y_largos():
    ddl = ia.ddl_tabla("x")
    assert "KEY `idx_id` (`Id`)" in ddl and "`descripcion_mercancia_pht` varchar(1000)" in ddl
    assert "DEFAULT CHARSET=latin1" in ddl and ddl.count("DEFAULT NULL") == 39


# ------------------------------------------------------------------------- plan

def _excel(filas_crudas):
    filas = [ia.normalizar(f) for f in filas_crudas]
    return ia.Excel(filas, [ia.huella(f) for f in filas],
                    Counter(f[ia.I_FECHA].strftime("%Y-%m") for f in filas), ia.Calidad(), ia.HOJA, {})


def _publicado(filas_crudas, primer_id=1, **extra):
    pub = ia.Publicado(existe=True, **extra)
    por_huella = {}
    for k, f in enumerate(filas_crudas):
        d = ia.normalizar(f)
        por_huella.setdefault(ia.huella(d), []).append(primer_id + k)
        mes = d[ia.I_FECHA].strftime("%Y-%m")
        pub.por_mes[mes] += 1
        pub.mes_de_id[primer_id + k] = mes
    pub.por_huella, pub.filas, pub.max_id = por_huella, len(filas_crudas), primer_id + len(filas_crudas) - 1
    return pub


A = _fila_excel()
B = _fila_excel(p_activo_pht="Abacavir B")
C = _fila_excel(fecha_aceptacion=datetime(2026, 9, 3), p_activo_pht="Nuevo")
D = _fila_excel(fecha_aceptacion=datetime(2026, 9, 4), p_activo_pht="Nuevo 2")


def test_plan_tabla_inexistente_es_completa():
    plan = ia.planificar(_excel([A, B]), ia.Publicado(existe=False))
    assert plan.estrategia == "completa" and plan.insertar == [0, 1]


def test_plan_sin_cambios():
    plan = ia.planificar(_excel([A, B]), _publicado([B, A]))
    assert plan.estrategia == "sin cambios" and plan.iguales == 2 and not plan.insertar and not plan.borrar


def test_plan_incremental_respeta_duplicados():
    """A está dos veces en el Excel y una en la tabla: se inserta una sola copia más."""
    plan = ia.planificar(_excel([A, A, B, C]), _publicado([A, B, D], primer_id=10))
    assert plan.estrategia == "incremental"
    assert sorted(plan.insertar) == [1, 3] or sorted(plan.insertar) == [0, 3]
    assert plan.borrar == [12] and plan.iguales == 2


def test_plan_estructura_distinta_o_ids_malos_es_completa():
    assert ia.planificar(_excel([A]), _publicado([A], estructura="falta el índice idx_id")).estrategia == "completa"
    pub = _publicado([A])
    pub.ids_ok = False
    assert ia.planificar(_excel([A, C]), pub).estrategia == "completa"


def test_plan_cambios_masivos_es_completa(monkeypatch):
    monkeypatch.setattr(ia, "MAX_INCREMENTAL", 1)
    assert ia.planificar(_excel([A, B, C]), _publicado([D])).estrategia == "completa"


def test_cambios_por_mes():
    excel, pub = _excel([A, C]), _publicado([A, D])
    plan = ia.planificar(excel, pub)
    assert ia.cambios_por_mes(excel, plan, pub) == ["2026-09 +1/-1"]


# ------------------------------------------------------------------------ frenos

def test_freno_archivo_mas_antiguo():
    excel, pub = _excel([A]), _publicado([A, C])
    with pytest.raises(ia.ErrorCarga, match="más antiguo"):
        ia.revisar_contra_publicado(excel, pub, "prime", False, False, log=lambda m: None)
    ia.revisar_contra_publicado(excel, pub, "prime", True, True, log=lambda m: None)


def test_freno_archivo_recortado_o_meses_perdidos():
    excel = _excel([C])
    pub = _publicado([A, B, C, D])
    with pytest.raises(ia.ErrorCarga, match="archivo correcto"):
        ia.revisar_contra_publicado(excel, pub, "clasico", False, False, log=lambda m: None)
    avisos = []
    ia.revisar_contra_publicado(excel, pub, "clasico", False, True, log=avisos.append)
    assert any("2020-05" in a for a in avisos)


def test_revertir_a_proposito_no_frena_por_los_meses_posteriores():
    """Volver a sep-2026 cuando está publicado oct-2026: oct falta por definición."""
    sep = [_fila_excel(fecha_aceptacion=datetime(2026, 9, 1 + k), p_activo_pht=f"P{k}") for k in range(10)]
    excel = _excel(sep)
    pub = _publicado(sep + [_fila_excel(fecha_aceptacion=datetime(2026, 10, 2))])
    with pytest.raises(ia.ErrorCarga, match="más antiguo"):
        ia.revisar_contra_publicado(excel, pub, "prime", False, False, log=lambda m: None)
    ia.revisar_contra_publicado(excel, pub, "prime", True, False, log=lambda m: None)


def test_sin_publicado_no_frena():
    ia.revisar_contra_publicado(_excel([A]), ia.Publicado(existe=False), "clasico", False, False, log=print)


class _CnOcupado:
    """Conexión falsa: Threads_running alto las primeras veces."""

    def __init__(self, valores):
        self.valores = list(valores)

    def cursor(self):
        cn = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                self.v = cn.valores.pop(0)

            def fetchone(self):
                return ("Threads_running", str(self.v))
        return Cur()


def test_espera_si_el_servidor_esta_ocupado(monkeypatch):
    esperas = []
    monkeypatch.setattr(ia.time, "sleep", esperas.append)
    avisos = []
    ia._esperar_si_ocupado(_CnOcupado([50, 40, 3]), "prime", avisos.append)
    assert len(esperas) == 2 and len(avisos) == 1
