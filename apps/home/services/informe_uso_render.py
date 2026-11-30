# -*- encoding: utf-8 -*-
"""
Salidas del informe de uso de RecuérdaMe: gráficos SVG en línea, CSV restringido
y PDF (WeasyPrint). No requiere librerías de gráficos: el SVG se genera a mano
con todo el texto escapado.
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import datetime
from html import escape

from django.template.loader import render_to_string
from django.utils.safestring import mark_safe

from . import hc_pdf
from .recuerdame_analytics import _celda_segura
from .recuerdame_informe_uso import MIN_GRUPO, TEXTO_SUPRIMIDO

logger = logging.getLogger(__name__)

COLOR_BARRA = "#5e72e4"
COLOR_TEXTO = "#32325d"
COLOR_SUPRIMIDO = "#adb5bd"

SECCIONES_CSV = (
    ("pacientes", "Pacientes con vínculo individual de alta confianza"),
    ("franjas", "Franjas de intervención"),
    ("sesiones_juego", "Sesiones de juego"),
)


# ---------------------------------------------------------------------------
# SVG
# ---------------------------------------------------------------------------


def _fmt_valor(valor):
    if valor is None:
        return f"<{MIN_GRUPO}"
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    return str(valor)


def svg_barras_verticales(etiquetas, valores, ancho=560, alto=190):
    """Barras verticales. Un valor ``None`` se dibuja como grupo suprimido (``<5``)."""
    n = len(etiquetas)
    if not n:
        return ""
    margen_izq, margen_der, margen_sup, margen_inf = 8, 8, 18, 28
    area_w = ancho - margen_izq - margen_der
    area_h = alto - margen_sup - margen_inf
    maximo = max((v for v in valores if v), default=0) or 1
    paso = area_w / n
    grosor = max(paso * 0.7, 2)
    partes = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {ancho} {alto}" '
        f'width="{ancho}" height="{alto}" role="img" font-family="DejaVu Sans, Helvetica, Arial, sans-serif" font-size="8">'
    ]
    base = margen_sup + area_h
    partes.append(f'<line x1="{margen_izq}" y1="{base}" x2="{ancho - margen_der}" y2="{base}" stroke="#ced4da" stroke-width="1"/>')
    saltar = max(1, round(n / 14))
    for i, (etiqueta, valor) in enumerate(zip(etiquetas, valores)):
        x = margen_izq + i * paso + (paso - grosor) / 2
        if valor is None:
            alto_barra, color = 4, COLOR_SUPRIMIDO
        else:
            alto_barra = area_h * (valor / maximo) if valor else 0
            color = COLOR_BARRA
        y = base - alto_barra
        if alto_barra > 0:
            partes.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{grosor:.1f}" height="{alto_barra:.1f}" fill="{color}"/>')
        if n <= 24 or valor:
            partes.append(
                f'<text x="{x + grosor / 2:.1f}" y="{max(y - 3, 9):.1f}" text-anchor="middle" fill="{COLOR_TEXTO}">'
                f"{escape(_fmt_valor(valor))}</text>"
            )
        if i % saltar == 0:
            partes.append(
                f'<text x="{x + grosor / 2:.1f}" y="{alto - 12}" text-anchor="middle" fill="{COLOR_TEXTO}">{escape(str(etiqueta))}</text>'
            )
    partes.append("</svg>")
    return mark_safe("".join(partes))


def svg_barras_horizontales(etiquetas, valores, ancho=560, fila=16):
    """Barras horizontales con etiqueta a la izquierda."""
    n = len(etiquetas)
    if not n:
        return ""
    margen_izq, margen_der = 150, 40
    alto = n * fila + 8
    area_w = ancho - margen_izq - margen_der
    maximo = max((v for v in valores if v), default=0) or 1
    partes = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {ancho} {alto}" '
        f'width="{ancho}" height="{alto}" role="img" font-family="DejaVu Sans, Helvetica, Arial, sans-serif" font-size="8">'
    ]
    for i, (etiqueta, valor) in enumerate(zip(etiquetas, valores)):
        y = 4 + i * fila
        largo = 3 if valor is None else area_w * (valor / maximo) if valor else 0
        color = COLOR_SUPRIMIDO if valor is None else COLOR_BARRA
        partes.append(
            f'<text x="{margen_izq - 6}" y="{y + 10}" text-anchor="end" fill="{COLOR_TEXTO}">{escape(str(etiqueta))}</text>'
        )
        if largo > 0:
            partes.append(f'<rect x="{margen_izq}" y="{y + 2}" width="{largo:.1f}" height="{fila - 6}" fill="{color}"/>')
        partes.append(
            f'<text x="{margen_izq + largo + 4:.1f}" y="{y + 10}" fill="{COLOR_TEXTO}">{escape(_fmt_valor(valor))}</text>'
        )
    partes.append("</svg>")
    return mark_safe("".join(partes))


def svg_grafico(grafico):
    """SVG para un gráfico del informe (``tipo`` = ``barras_verticales`` | ``barras_horizontales``)."""
    if grafico["tipo"] == "barras_horizontales":
        return svg_barras_horizontales(grafico["etiquetas"], grafico["valores"])
    return svg_barras_verticales(grafico["etiquetas"], grafico["valores"])


def con_svg(informe):
    """Copia ligera del informe con ``svg`` en cada gráfico, lista para las plantillas."""
    bloques = []
    for bloque in informe["bloques"]:
        graficos = [{**g, "svg": svg_grafico(g)} for g in bloque["graficos"]]
        bloques.append({**bloque, "graficos": graficos})
    return {k: v for k, v in informe.items() if k != "csv"} | {"bloques": bloques}


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def construir_csv(informe):
    """CSV restringido (``;`` con BOM): una sección por tabla, protegido contra fórmulas."""
    salida = io.StringIO()
    salida.write("\ufeff")
    escritor = csv.writer(salida, delimiter=";")
    ventana = informe.get("ventana") or {}
    escritor.writerow(["# Informe de uso RecuérdaMe (descarga restringida a investigación)"])
    escritor.writerow(
        ["# Ventana de intervenciones", ventana.get("inicio", ""), ventana.get("fin", "")]
    )
    escritor.writerow(
        [f"# Contiene person_id anónimos; los grupos con menos de {MIN_GRUPO} personas no deben reportarse"]
    )
    for clave, titulo in SECCIONES_CSV:
        tabla = informe["csv"][clave]
        escritor.writerow([])
        escritor.writerow([f"# {titulo}"])
        escritor.writerow(tabla["columnas"])
        for fila in tabla["filas"]:
            escritor.writerow([_celda_segura(valor) for valor in fila])
    return salida.getvalue()


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


def render_informe_html(informe):
    """HTML del PDF de investigación (membrete propio, sin datos de paciente)."""
    contexto = {
        "informe": con_svg(informe),
        "membrete_titulo": "INFORME DE USO Y BIOMARCADORES DIGITALES",
        "membrete_subtitulo": "RecuérdaMe · ventana de intervenciones",
        "titulo_documento": "Informe de uso RecuérdaMe",
        "logo_gruneco_path": hc_pdf._logo_gruneco_path(),
        "logo_udea_path": hc_pdf._logo_udea_path(),
        "print_css": mark_safe(hc_pdf._load_print_css()),
        "texto_suprimido": TEXTO_SUPRIMIDO,
    }
    return render_to_string("pdf/informe_uso.html", contexto)


def construir_pdf_informe(informe):
    """Bytes del PDF o ``None`` si WeasyPrint falla."""
    try:
        return hc_pdf.html_to_pdf_bytes(render_informe_html(informe))
    except Exception as exc:  # noqa: BLE001 - se registra y la vista responde con error legible
        logger.exception("WeasyPrint falló para el informe de uso: %s", exc)
        return None


def nombre_archivo(extension):
    return f"Informe_uso_RecuerdaMe_{datetime.now().strftime('%Y%m%d')}.{extension}"
