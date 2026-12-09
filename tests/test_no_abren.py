"""Pruebas de la regla "actas que no abren" y de la salida por proxy del portal.

Correr:  python3 -m pytest tests/test_no_abren.py -q   (no toca la BD ni la red)"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cierre_adj import mercadopublico as mp, no_abren as na  # noqa: E402

D0 = datetime(2026, 11, 27, 6, 38)


def _dia(n, tipo, msj):
    return (D0 + timedelta(days=n), tipo, msj)


# Mensajes reales de errores_procesamiento (cierre de ia-mp y proceso diario del clásico).
RED = ("ErrorTemporalAPI", "Error de red después de 3 intentos")
TIMEOUT = ("ErrorTemporalAPI", "Timeout después de 3 intentos")
HTTP500 = ("ErrorTemporal", "portal sin respuesta: HTTP 500")
B403_CIERRE = ("ErrorTemporal", "portal sin respuesta: HTTP 403")
B403_DIARIO = ("HTTPError", "403 Client Error: Forbidden for url: https://www.mercadopublico.cl/Procurement/Modules/RFB")
B429 = ("HTTPError", "429 Client Error: Too Many Requests for url: https://www.mercadopublico.cl/x")
BLOQ = ("Bloqueado", "portal bloquea la IP: HTTP 403; proxy cl: HTTP 403")
SIN_ACTA = ("SinActa", "Sin acta de adjudicación ni deserción (estado en MP: revocada)")
SIN_ACTA_DIARIO = ("LicitacionNoEncontradaError", "No tiene acta de adjudicación")


@pytest.mark.parametrize("fila,esperado", [
    (RED, "portal"), (TIMEOUT, "portal"), (HTTP500, "portal"),
    (B403_CIERRE, "bloqueo"), (B403_DIARIO, "bloqueo"), (B429, "bloqueo"), (BLOQ, "bloqueo"),
    (SIN_ACTA, "sin_acta"), (SIN_ACTA_DIARIO, "sin_acta"),
    (("LicitacionNoEncontradaError", "Licitación 1000-25-LE25 no encontrada (404)"), "sin_acta"),
    # un 5xx cuya URL trae "403" en el código de licitación NO es un bloqueo
    (("HTTPError", "500 Server Error: Internal Server Error for url: https://x/?idlicitacion=403-5-LE26"), "portal"),
])
def test_tipo_de_error(fila, esperado):
    assert na.tipo_de_error(*fila) == esperado


def test_acta_rota_no_frena_el_sello():
    # 897096-1-LE126 al 1-dic-2026: 8 intentos reales en 5 días, nunca abrió.
    errores = [_dia(0, *RED), _dia(0, *RED), _dia(0, *RED), _dia(1, *RED), _dia(2, *RED), _dia(3, *RED),
               _dia(4, *HTTP500), _dia(4, *HTTP500)]
    d = na.clasificar("897096-1-LE126", errores, 8)
    assert (d.categoria, d.intentos_reales, d.dias, d.bloqueos) == ("no_abre", 8, 5, 0)


def test_solo_bloqueos_sigue_bloqueando():
    # 875646-55-LR26, 1 al 6-nov-2026: seis 403 y ni un intento real. Faltaba un acta de verdad.
    d = na.clasificar("875646-55-LR26", [_dia(n, *B403_CIERRE) for n in range(6)], 6)
    assert (d.categoria, d.intentos_reales, d.bloqueos) == ("pendiente", 0, 6)


def test_los_bloqueos_no_cuentan_como_intento():
    # 2 intentos reales + 10 bloqueos en 12 días: sigue sin evidencia.
    errores = [_dia(0, *HTTP500), _dia(1, *HTTP500)] + [_dia(n, *B403_DIARIO) for n in range(2, 12)]
    assert na.clasificar("x", errores, 12).categoria == "pendiente"


def test_un_bloqueo_no_tapa_el_diagnostico():
    # Octubre 2026 el 7-dic: "sin acta" de siempre y un 403 al final lo volvía "pendiente por error".
    sin_acta = [_dia(n, *SIN_ACTA) for n in range(4)] + [_dia(5, *B403_CIERRE)]
    assert na.clasificar("1410-50-LR24", sin_acta, 5).categoria == "sin_acta"
    rota = [_dia(n, *HTTP500) for n in range(6)] + [_dia(7, *BLOQ)]
    assert na.clasificar("869591-2-LE126", rota, 6).categoria == "no_abre"


def test_varios_fallos_el_mismo_dia_no_alcanzan():
    # Un corte del portal de una hora no es un acta rota.
    assert na.clasificar("x", [_dia(0, *HTTP500)] * 8, 8).categoria == "pendiente"


def test_sin_historial_usa_el_contador_viejo():
    assert na.clasificar("x", [], 20).categoria == "no_abre"
    assert na.clasificar("x", [], 3).categoria == "pendiente"


def test_el_mes_mas_reciente_va_arriba():
    from cierre_adj import correo
    filas = [{"mes": "2026-09", "licitacion": "3932-1-LP26", "categoria": "no_abre"},
             {"mes": "2026-11", "licitacion": "897096-1-LE126", "categoria": "no_abre"},
             {"mes": "2025-08", "licitacion": "634-63-LP25", "categoria": "sin_acta"},
             {"mes": "2026-11", "licitacion": "1410-59-LP25", "categoria": "sin_acta"}]
    assert [f["licitacion"] for f in na.mas_reciente_primero(filas)] == [
        "1410-59-LP25", "897096-1-LE126", "3932-1-LP26", "634-63-LP25"]
    tabla = correo.tabla_no_abren(filas)
    assert tabla.index("2026-11") < tabla.index("2026-09") < tabla.index("2025-08")


# ------------------------------------------------------------- proxy ---

class _Resp:
    def __init__(self, codigo, texto="<html><span id='a'>ok</span></html>"):
        self.status_code, self.text = codigo, texto

    def raise_for_status(self):
        if self.status_code >= 400:
            raise mp.requests.HTTPError(str(self.status_code))


class _Sesion:
    """Responde `directo` sin proxy y `por_proxy[región]` con proxy."""

    def __init__(self, directo, por_proxy=None):
        self.directo, self.por_proxy, self.llamadas = directo, por_proxy or {}, []

    def get(self, url, timeout=None, proxies=None):
        if proxies is None:
            self.llamadas.append("directo")
            return _Resp(self.directo)
        region = proxies["https"].split("-region-")[1].split(":")[0]
        self.llamadas.append(region)
        return _Resp(self.por_proxy.get(region, 403))


@pytest.fixture
def portal(monkeypatch):
    monkeypatch.setattr(mp.time, "sleep", lambda s: None)
    monkeypatch.setattr(mp, "_directo_bloqueado_hasta", 0.0)
    monkeypatch.setattr(mp, "uso_proxy", {"bloqueos": 0, "paginas_por_proxy": 0, "fallos_proxy": 0})
    monkeypatch.setattr(mp, "PROXY_BASE", "usuario")
    monkeypatch.setattr(mp, "PROXY_CLAVE", "cl@ve:rara")
    monkeypatch.setattr(mp, "PROXY_GATEWAY", "proxy.ejemplo:2334")
    monkeypatch.setattr(mp, "PROXY_REGIONES", ("cl", "ar", "pe"))
    return mp


def test_403_directo_sale_por_proxy(portal):
    s = _Sesion(403, {"cl": 200})
    assert portal._html("https://x", s).find(id="a").text == "ok"
    assert s.llamadas == ["directo", "cl"]          # no insiste contra el bloqueo
    assert portal.uso_proxy == {"bloqueos": 1, "paginas_por_proxy": 1, "fallos_proxy": 0}
    # la siguiente página va directo al proxy mientras dure el bloqueo
    portal._html("https://x", s)
    assert s.llamadas == ["directo", "cl", "cl"]


def test_403_tambien_por_proxy_es_bloqueado(portal):
    s = _Sesion(403, {})
    with pytest.raises(portal.Bloqueado):
        portal._html("https://x", s)
    assert s.llamadas == ["directo", "cl", "ar", "pe"]


def test_403_sin_proxy_configurado_es_bloqueado(portal, monkeypatch):
    # Sin proxy se insiste por la IP directa como antes (los 403 llegan intercalados
    # con respuestas buenas) y nunca se salta el intento directo de la página siguiente.
    monkeypatch.setattr(portal, "PROXY_CLAVE", "")
    s = _Sesion(403)
    for _ in range(2):
        with pytest.raises(portal.Bloqueado, match="no hay proxy configurado"):
            portal._html("https://x", s)
    assert s.llamadas == ["directo"] * (2 * len(portal.TIMEOUTS_PORTAL))


def test_500_tras_un_403_sin_proxy_es_error_del_portal(portal, monkeypatch):
    monkeypatch.setattr(portal, "PROXY_CLAVE", "")

    class _Mixta(_Sesion):
        def get(self, url, timeout=None, proxies=None):
            self.llamadas.append("directo")
            return _Resp(403 if len(self.llamadas) == 1 else 500)

    with pytest.raises(portal.ErrorTemporal) as exc:
        portal._html("https://x", _Mixta(0))
    assert not isinstance(exc.value, portal.Bloqueado)


def test_500_no_es_bloqueo_ni_usa_proxy(portal):
    s = _Sesion(500)
    with pytest.raises(portal.ErrorTemporal) as exc:
        portal._html("https://x", s)
    assert not isinstance(exc.value, portal.Bloqueado)
    assert set(s.llamadas) == {"directo"}


def test_500_por_proxy_es_error_real_del_acta(portal):
    # Bloqueada la IP directa, el portal responde 500 por una IP limpia: es el acta, no el bloqueo.
    with pytest.raises(portal.ErrorTemporal) as exc:
        portal._html("https://x", _Sesion(403, {"cl": 500, "ar": 500, "pe": 500}))
    assert not isinstance(exc.value, portal.Bloqueado)
    assert na.tipo_de_error(type(exc.value).__name__, str(exc.value)) == "portal"


def test_clave_del_proxy_va_escapada(portal):
    assert portal._proxies("cl")["https"] == "http://usuario-region-cl:cl%40ve%3Arara@proxy.ejemplo:2334"


def test_el_historico_va_a_tecnicos_y_gerencia_sin_repetir(monkeypatch):
    import actas_no_abren
    import correos
    from cierre_adj import correo
    monkeypatch.setattr(correo, "DESTINOS", ["soporte.ti@pharmatender.cl", "M.Saavedra@pharmatender.cl"])
    monkeypatch.delenv("CORREO_ACTAS_NO_ABREN_DESTINOS", raising=False)
    casillas = [c for _, c in correos.getaddresses([actas_no_abren.destinos()])]
    assert casillas == ["soporte.ti@pharmatender.cl", "M.Saavedra@pharmatender.cl",
                        "m.moraga@pharmatender.cl", "h.opazo@pharmatender.cl"]
