# -*- encoding: utf-8 -*-
"""
Informe de uso y biomarcadores digitales de RecuérdaMe en la ventana de
intervenciones (examen form builder 56 por defecto).

Dos capas:

- ``calcular_informe(datos)``: función pura. Recibe los insumos ya consultados
  (PostHog, API de actividad, formularios, cruce clínico) y devuelve el informe:
  un bloque por pregunta del investigador y las
  tablas restringidas para el CSV.
- ``generar_informe(date_from, date_to)``: orquesta las consultas y llama a la
  función pura.

Reglas de privacidad aplicadas en código:

- Grupos con menos de ``MIN_GRUPO`` personas: las métricas derivadas (medianas,
  porcentajes, totales) se suprimen y la celda muestra solo ``n = k`` (ver
  ``texto_suprimido``). Los conteos de personas se muestran tal cual.
- Los bloques (HTML y PDF) no contienen nombres, correos ni documentos.
- ``person_id`` solo aparece en ``informe["csv"]`` (descarga restringida).
- Nivel paciente solo con ``match_scope=paciente`` y confianza alta.
- Lenguaje descriptivo: sin causalidad ni diagnóstico.
"""
from __future__ import annotations

import logging
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from apps.home.models import Visita

from . import (
    recuerdame_activity_api,
    recuerdame_analytics,
    recuerdame_anosognosia_cruce,
)
from .exam_view_context import resolver_aqd_anosognosia_visita

logger = logging.getLogger(__name__)

ZONA = ZoneInfo("America/Bogota")

MIN_GRUPO = 5
SIN_DATO = "–"

ESTADO_OK = "ok"
ESTADO_PARCIAL = "parcial"
ESTADO_PENDIENTE = "pendiente_api"
ESTADO_SIN_DATOS = "sin_datos"
ETIQUETAS_ESTADO = {
    ESTADO_OK: "Disponible",
    ESTADO_PARCIAL: "Parcial",
    ESTADO_PENDIENTE: "Pendiente de API",
    ESTADO_SIN_DATOS: "Sin datos",
}

# Formularios de RecuérdaMe (``form_id``) que se resumen en el bloque de módulos.
FORMULARIOS = {
    1001: "Módulo 1",
    1002: "Módulo 2",
    1003: "Módulo 3",
    1004: "Módulo 4",
    1013: "Diario funcional",
    2001: "Encuesta 2001",
    2002: "Encuesta 2002",
}

ETIQUETAS_CATEGORIA = {
    **recuerdame_analytics.SECCIONES,
    "login": "Ingreso (login)",
    "registro": "Registro",
    "recuperacion": "Recuperación de contraseña",
    "modulos": "Módulos 1 a 5",
    "diario": "Diario funcional",
    "feedback": "Retroalimentación",
    recuerdame_analytics.CATEGORIA_OTRA: "Otras páginas",
}

DIAS_SEMANA = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")

PREGUNTAS = (
    ("adopcion", "Adopción", "¿Cuántos participantes y acompañantes usaron la aplicación, durante cuántos días y con qué adherencia?"),
    ("navegacion", "Navegación", "¿Qué módulos se consumen más y cuáles casi no se abren? ¿Acompañantes y participantes usan secciones distintas?"),
    ("tendencia", "Tendencia", "¿Cómo cambia el uso por semana y alrededor de cada intervención? (descriptivo)"),
    ("friccion", "Fricción", "¿Dónde se frustran las personas y hay abandono en ingreso, registro o recuperación de contraseña?"),
    ("intensidad", "Intensidad y sesiones", "¿Cuánto dura cada sesión, cuántos clics hay por sesión y en qué secciones y botones se concentran?"),
    ("juego", "Juego", "¿Cuántas sesiones y minutos de juego hay frente a lo esperado por mes y cómo evoluciona el puntaje por juego?"),
    ("acceso", "Acceso", "¿Qué días y a qué horas se ingresa y cuántos días con ingreso tiene cada persona?"),
    ("modulos", "Módulos y diario", "¿Qué porcentaje completa los módulos 1 a 4, el diario funcional y las encuestas 2001 y 2002?"),
    ("asistencia", "Asistencia", "¿Cómo se relaciona la asistencia a eventos con el uso de la aplicación?"),
    ("anosognosia", "Anosognosia", "¿El uso difiere entre quienes tienen y no tienen conciencia de enfermedad (AQD)? Solo agregado."),
    ("calidad", "Calidad de datos", "¿Qué porcentaje de las sesiones se vinculó con RecuérdaMe y con qué ámbito y confianza?"),
)


# ---------------------------------------------------------------------------
# Utilidades estadísticas y de supresión
# ---------------------------------------------------------------------------


def _num(valor, defecto=0.0):
    try:
        if valor is None or valor == "":
            return defecto
        return float(valor)
    except (TypeError, ValueError):
        return defecto


def _percentil(valores, p):
    valores = sorted(valores)
    if not valores:
        return None
    if len(valores) == 1:
        return valores[0]
    posicion = (len(valores) - 1) * p
    base = int(posicion)
    resto = posicion - base
    if base + 1 >= len(valores):
        return valores[base]
    return valores[base] + (valores[base + 1] - valores[base]) * resto


def resumen_numerico(valores, decimales=1):
    """Mediana y rango intercuartílico; suprimido si hay menos de ``MIN_GRUPO`` personas."""
    valores = [float(v) for v in valores if v is not None]
    n = len(valores)
    if n < MIN_GRUPO:
        return {"n": n, "suprimido": True, "mediana": None, "p25": None, "p75": None}
    return {
        "n": n,
        "suprimido": False,
        "mediana": round(statistics.median(valores), decimales),
        "p25": round(_percentil(valores, 0.25), decimales),
        "p75": round(_percentil(valores, 0.75), decimales),
    }


def texto_suprimido(n):
    """Celda de una métrica suprimida: solo el número de personas del grupo."""
    return f"n = {n}"


def texto_mediana(resumen, sufijo=""):
    """«mediana (p25–p75)» o ``texto_suprimido`` con el n del resumen."""
    if resumen["suprimido"]:
        return texto_suprimido(resumen["n"])
    return f"{resumen['mediana']}{sufijo} ({resumen['p25']}–{resumen['p75']})"


def porcentaje(parte, total, decimales=1):
    if not total:
        return SIN_DATO
    return f"{round(100.0 * parte / total, decimales)}%"


def porcentaje_personas(parte, total):
    """Porcentaje solo si el grupo tiene al menos ``MIN_GRUPO`` personas."""
    if 0 < parte < MIN_GRUPO:
        return texto_suprimido(parte)
    return porcentaje(parte, total)


# ---------------------------------------------------------------------------
# Estructuras de bloque
# ---------------------------------------------------------------------------


def _meta_pregunta(clave):
    for indice, (c, titulo, pregunta) in enumerate(PREGUNTAS, start=1):
        if c == clave:
            return indice, titulo, pregunta
    raise KeyError(clave)


def _bloque(clave, estado, n, lectura, kpis=None, tablas=None, graficos=None, notas=None, titular=""):
    numero, titulo, pregunta = _meta_pregunta(clave)
    return {
        "clave": clave,
        "numero": f"{numero:02d}",
        "titulo": titulo,
        "pregunta": pregunta,
        "titular": titular or titulo,
        "estado": estado,
        "estado_texto": ETIQUETAS_ESTADO[estado],
        "n": n,
        "lectura": lectura,
        "kpis": kpis or [],
        "tablas": tablas or [],
        "graficos": graficos or [],
        "notas": notas or [],
    }


def _kpi(etiqueta, valor, detalle=""):
    return {"etiqueta": etiqueta, "valor": valor, "detalle": detalle}


def _tabla(titulo, columnas, filas, filtrable=False, nota=""):
    return {
        "titulo": titulo,
        "columnas": columnas,
        "filas": filas,
        "filtrable": filtrable,
        "nota": nota,
    }


def _grafico(titulo, tipo, etiquetas, valores, unidad="", destacados=None):
    """``destacados``: índices de las barras que cuentan la historia (se dibujan en color)."""
    return {
        "titulo": titulo,
        "tipo": tipo,
        "etiquetas": etiquetas,
        "valores": valores,
        "unidad": unidad,
        "destacados": list(destacados or []),
    }


def _pendiente(clave, motivo):
    return _bloque(
        clave,
        ESTADO_PENDIENTE,
        None,
        f"Pendiente de API: {motivo}",
        notas=["La sección se completa automáticamente cuando la API de RecuérdaMe entrega estos datos."],
        titular="Pendiente de datos de la API de RecuérdaMe",
    )


def _sin_datos(clave, motivo):
    return _bloque(clave, ESTADO_SIN_DATOS, None, motivo, titular="Sin datos en la ventana")


def _rol_usuario(usuario):
    clave = recuerdame_analytics._clave(usuario.get("rol_aproximado"))
    rol = recuerdame_analytics.ROLES.get(clave)
    if rol in ("Participante", "Acompañante"):
        return rol
    return "Sin determinar"


# ---------------------------------------------------------------------------
# Bloques PostHog
# ---------------------------------------------------------------------------


def _bloque_adopcion(datos):
    usuarios = datos.get("usuarios") or []
    n = len(usuarios)
    if not n:
        return _sin_datos("adopcion", "PostHog no devolvió personas con actividad en la ventana.")

    adherencia = [recuerdame_analytics._adherencia_pct(u) for u in usuarios]
    dias_activos = [recuerdame_analytics._entero(u.get("dias_activos")) for u in usuarios]
    sesiones = [recuerdame_analytics._entero(u.get("sesiones")) for u in usuarios]
    pocas = sum(1 for s in sesiones if s <= 2)

    kpis = [
        _kpi("Personas con actividad", n, "PostHog, ventana de intervenciones"),
        _kpi("Adherencia mediana", texto_mediana(resumen_numerico(adherencia), "%"), f"n = {n}"),
        _kpi("Días activos (mediana)", texto_mediana(resumen_numerico(dias_activos)), f"n = {n}"),
        _kpi("Sesiones (mediana)", texto_mediana(resumen_numerico(sesiones)), f"n = {n}"),
        _kpi("Personas con 1 o 2 sesiones", pocas, porcentaje_personas(pocas, n)),
    ]

    por_rol = defaultdict(list)
    for usuario, adh, dias, ses in zip(usuarios, adherencia, dias_activos, sesiones):
        por_rol[_rol_usuario(usuario)].append((adh, dias, ses))
    filas_rol = []
    for rol in ("Participante", "Acompañante", "Sin determinar"):
        grupo = por_rol.get(rol, [])
        filas_rol.append(
            [
                rol,
                len(grupo),
                texto_mediana(resumen_numerico([g[0] for g in grupo]), "%"),
                texto_mediana(resumen_numerico([g[1] for g in grupo])),
                texto_mediana(resumen_numerico([g[2] for g in grupo])),
            ]
        )

    bandas = [("0–10%", 0, 10), ("10–25%", 10, 25), ("25–50%", 25, 50), ("50–100%", 50, 101)]
    conteos = [sum(1 for a in adherencia if desde <= a < hasta) for _, desde, hasta in bandas]
    filas_bandas = [
        [etiqueta, c, porcentaje_personas(c, n)]
        for (etiqueta, _, _), c in zip(bandas, conteos)
    ]
    resumen_adherencia = resumen_numerico(adherencia)
    if resumen_adherencia["suprimido"]:
        titular = f"{n} personas usaron RecuérdaMe en la ventana"
    else:
        titular = f"{n} personas usaron RecuérdaMe; la adherencia mediana es {resumen_adherencia['mediana']}%"
    lectura = (
        f"{n} personas tuvieron actividad. La adherencia mediana fue "
        f"{texto_mediana(resumen_numerico(adherencia), '%')}; personas con una o dos sesiones: "
        f"{pocas} ({porcentaje_personas(pocas, n)}). Cifras descriptivas."
    )
    return _bloque(
        "adopcion",
        ESTADO_OK,
        n,
        lectura,
        titular=titular,
        kpis=kpis,
        tablas=[
            _tabla(
                "Adherencia por rol aproximado",
                ["Rol", "Personas", "Adherencia (mediana, p25–p75)", "Días activos", "Sesiones"],
                filas_rol,
            ),
            _tabla(
                "Distribución de la adherencia",
                ["Banda de adherencia", "Personas", "Porcentaje"],
                filas_bandas,
            ),
        ],
        graficos=[
            _grafico(
                "Personas por banda de adherencia",
                "barras_verticales",
                [b[0] for b in bandas],
                conteos,
                "personas",
                destacados=[max(range(len(conteos)), key=lambda i: conteos[i])] if any(conteos) else [],
            )
        ],
    )


def _bloque_navegacion(datos):
    usuarios = datos.get("usuarios") or []
    n = len(usuarios)
    if not n:
        return _sin_datos("navegacion", "PostHog no devolvió personas con actividad en la ventana.")

    secciones = recuerdame_analytics.SECCIONES
    filas = []
    vistas_totales = []
    poco_abiertas = []
    for clave, etiqueta in secciones.items():
        vistas = [recuerdame_analytics._entero(u.get(f"vistas_{clave}")) for u in usuarios]
        total = sum(vistas)
        personas = sum(1 for v in vistas if v > 0)
        vistas_totales.append(total)
        if personas * 10 < n:
            poco_abiertas.append(etiqueta)
        filas.append([etiqueta, total, personas, porcentaje_personas(personas, n)])
    filas_orden = sorted(zip(filas, vistas_totales), key=lambda par: -par[1])
    filas = [f for f, _ in filas_orden]

    por_rol = defaultdict(list)
    for usuario in usuarios:
        por_rol[_rol_usuario(usuario)].append(usuario)
    grupos = [r for r in ("Participante", "Acompañante") if len(por_rol.get(r, [])) >= MIN_GRUPO]
    filas_rol = []
    for clave, etiqueta in secciones.items():
        fila = [etiqueta]
        for rol in ("Participante", "Acompañante"):
            grupo = por_rol.get(rol, [])
            if len(grupo) < MIN_GRUPO:
                fila.append(texto_suprimido(len(grupo)) if grupo else SIN_DATO)
                continue
            total_rol = sum(
                recuerdame_analytics._entero(u.get(f"vistas_{c}")) for u in grupo for c in secciones
            )
            vistas_rol = sum(recuerdame_analytics._entero(u.get(f"vistas_{clave}")) for u in grupo)
            fila.append(porcentaje(vistas_rol, total_rol))
        filas_rol.append(fila)

    ordenadas = sorted(zip(secciones.values(), vistas_totales), key=lambda par: -par[1])
    lectura = (
        f"Se registraron {sum(vistas_totales)} vistas de sección en {n} personas. "
        + (
            "Secciones abiertas por menos del 10% de las personas: " + ", ".join(poco_abiertas) + "."
            if poco_abiertas
            else "Todas las secciones fueron abiertas por al menos el 10% de las personas."
        )
    )
    notas = []
    if len(grupos) < 2:
        notas.append("La comparación por rol está suprimida: algún rol tiene menos de 5 personas.")
    total_vistas = sum(vistas_totales)
    top_secciones = [etiqueta for etiqueta, _ in ordenadas[:2]]
    if total_vistas and len(ordenadas) >= 2:
        parte_top = ordenadas[0][1] + ordenadas[1][1]
        titular = (
            f"{top_secciones[0]} y {top_secciones[1]} concentran el "
            f"{porcentaje(parte_top, total_vistas)} de las vistas de sección"
        )
    else:
        titular = f"Se registraron {total_vistas} vistas de sección en {n} personas"
    return _bloque(
        "navegacion",
        ESTADO_OK,
        n,
        lectura,
        titular=titular,
        tablas=[
            _tabla(
                "Vistas y personas por sección",
                ["Sección", "Vistas", "Personas", "% de personas"],
                filas,
                filtrable=True,
            ),
            _tabla(
                "Distribución de vistas por rol (% de las vistas de cada rol)",
                ["Sección", "Participantes", "Acompañantes"],
                filas_rol,
            ),
        ],
        graficos=[
            _grafico(
                "Vistas por sección",
                "barras_horizontales",
                [e for e, _ in ordenadas],
                [v for _, v in ordenadas],
                "vistas",
                destacados=[0, 1],
            )
        ],
        notas=notas,
    )


def _semana_inicio(dia):
    return dia - timedelta(days=dia.weekday())


def _parse_dia(texto):
    return datetime.strptime(str(texto)[:10], "%Y-%m-%d").date()


def _bloque_tendencia(datos):
    dau = datos.get("dau") or {}
    ventana = datos.get("ventana") or {}
    fechas_interv = [_parse_dia(f) for f in ventana.get("fechas_intervencion") or []]
    if not dau and not fechas_interv:
        return _sin_datos("tendencia", "No hay serie diaria de PostHog para la ventana.")

    dias_dau = sorted(_parse_dia(d) for d in dau)
    desde = min(dias_dau) if dias_dau else min(fechas_interv)
    hasta = max(dias_dau) if dias_dau else max(fechas_interv)

    def dau_dia(dia):
        return recuerdame_analytics._entero(dau.get(dia.isoformat(), 0))

    semanas = defaultdict(lambda: {"persona_dias": 0, "dias": 0, "intervenciones": 0})
    dia = desde
    while dia <= hasta:
        semana = semanas[_semana_inicio(dia)]
        semana["persona_dias"] += dau_dia(dia)
        semana["dias"] += 1
        dia += timedelta(days=1)
    for f in fechas_interv:
        if _semana_inicio(f) in semanas:
            semanas[_semana_inicio(f)]["intervenciones"] += 1
    filas_semana = []
    for inicio in sorted(semanas):
        s = semanas[inicio]
        filas_semana.append(
            [
                inicio.strftime("%d/%m/%Y"),
                s["persona_dias"],
                round(s["persona_dias"] / s["dias"], 1) if s["dias"] else 0,
                s["intervenciones"],
            ]
        )

    alrededor = []
    for f in sorted(set(fechas_interv)):
        antes = [dau_dia(f - timedelta(days=k)) for k in range(1, 8) if desde <= f - timedelta(days=k) <= hasta]
        despues = [dau_dia(f + timedelta(days=k)) for k in range(1, 8) if desde <= f + timedelta(days=k) <= hasta]
        alrededor.append(
            {
                "fecha": f,
                "antes": statistics.mean(antes) if antes else None,
                "dia": dau_dia(f) if desde <= f <= hasta else None,
                "despues": statistics.mean(despues) if despues else None,
            }
        )

    def promedio(campo):
        valores = [a[campo] for a in alrededor if a[campo] is not None]
        return round(statistics.mean(valores), 1) if valores else SIN_DATO

    filas_alrededor = [
        [
            a["fecha"].strftime("%d/%m/%Y"),
            round(a["antes"], 1) if a["antes"] is not None else SIN_DATO,
            a["dia"] if a["dia"] is not None else SIN_DATO,
            round(a["despues"], 1) if a["despues"] is not None else SIN_DATO,
        ]
        for a in alrededor
    ]
    filas_alrededor.append(["Promedio de las intervenciones", promedio("antes"), promedio("dia"), promedio("despues")])

    tablas = [
        _tabla(
            "Personas activas por semana (suma de personas-día)",
            ["Semana (lunes)", "Personas-día", "Promedio diario", "Intervenciones"],
            filas_semana,
        ),
        _tabla(
            "Personas activas por día alrededor de cada intervención",
            ["Fecha de intervención", "7 días antes (promedio)", "Día de la intervención", "7 días después (promedio)"],
            filas_alrededor,
            nota="Serie de toda la cohorte de PostHog; es una descripción temporal, no una comparación causal.",
        ),
    ]
    graficos = [
        _grafico(
            "Personas-día por semana (en color: semanas con intervención)",
            "barras_verticales",
            [fila[0][:5] for fila in filas_semana],
            [fila[1] for fila in filas_semana],
            "personas-día",
            destacados=[i for i, fila in enumerate(filas_semana) if fila[3]],
        )
    ]

    horas = _horas_en_intervenciones(datos.get("uso_intervencion"))
    if horas:
        graficos.append(
            _grafico("Vistas por hora en días de intervención", "barras_verticales", horas["etiquetas"], horas["valores"], "vistas")
        )

    prom_dia, prom_antes = promedio("dia"), promedio("antes")
    if isinstance(prom_dia, float) and isinstance(prom_antes, float):
        titular = (
            f"El día de cada intervención hay en promedio {prom_dia} personas activas, "
            f"frente a {prom_antes} en los 7 días previos"
        )
    else:
        titular = f"{len(fechas_interv)} fechas de intervención en la ventana"
    lectura = (
        f"Serie diaria de {len(dias_dau) or (hasta - desde).days + 1} días con {len(fechas_interv)} "
        f"fechas de intervención. Promedio de personas activas el día de la intervención: {promedio('dia')}; "
        f"en los 7 días previos: {promedio('antes')}; en los 7 posteriores: {promedio('despues')}. "
        "Descripción temporal sin interpretación causal."
    )
    return _bloque(
        "tendencia", ESTADO_OK, len(fechas_interv), lectura, tablas=tablas, graficos=graficos, titular=titular
    )


def _horas_en_intervenciones(filas):
    """Vistas por hora en días de intervención; horas con menos de 5 personas se suprimen."""
    if not filas:
        return None
    vistas = Counter()
    personas = defaultdict(set)
    for fila in filas:
        if fila.get("hora") is None:
            continue
        hora = int(fila["hora"])
        vistas[hora] += fila["vistas"]
        personas[hora].add(fila["person_id"])
    if not vistas:
        return None
    etiquetas = [f"{h:02d}" for h in range(24)]
    valores = [
        vistas.get(h, 0) if (not personas.get(h) or len(personas[h]) >= MIN_GRUPO) else None
        for h in range(24)
    ]
    return {"etiquetas": etiquetas, "valores": valores}


def _bloque_friccion(datos):
    filas = datos.get("uso_categoria")
    usuarios = datos.get("usuarios") or []
    if filas is None:
        return _sin_datos("friccion", "No fue posible consultar los eventos de PostHog (HogQL) en este momento.")
    if not filas:
        return _sin_datos("friccion", "PostHog no devolvió eventos para la ventana.")

    personas_totales = {f["person_id"] for f in filas}
    n = len(personas_totales)

    con_rageclick = {f["person_id"] for f in filas if f["rageclicks"] > 0}
    rageclicks_total = sum(f["rageclicks"] for f in filas)

    por_categoria = defaultdict(lambda: {"personas": set(), "vistas": 0, "salidas": 0, "rageclicks": 0, "rage_personas": set()})
    for f in filas:
        c = por_categoria[f["categoria"]]
        c["vistas"] += f["vistas"]
        c["salidas"] += f["salidas"]
        c["rageclicks"] += f["rageclicks"]
        if f["vistas"] > 0:
            c["personas"].add(f["person_id"])
        if f["rageclicks"] > 0:
            c["rage_personas"].add(f["person_id"])

    filas_acceso = []
    for categoria in recuerdame_analytics.CATEGORIAS_ACCESO:
        c = por_categoria.get(categoria)
        if c is None:
            filas_acceso.append([ETIQUETAS_CATEGORIA[categoria], 0, 0, 0, 0])
            continue
        filas_acceso.append(
            [
                ETIQUETAS_CATEGORIA[categoria],
                len(c["personas"]),
                c["vistas"],
                c["salidas"],
                len(c["rage_personas"]),
            ]
        )

    filas_rage = []
    for categoria, c in sorted(por_categoria.items(), key=lambda par: -par[1]["rageclicks"]):
        if c["rageclicks"] <= 0:
            continue
        filas_rage.append(
            [
                ETIQUETAS_CATEGORIA.get(categoria, categoria),
                len(c["rage_personas"]),
                c["rageclicks"] if len(c["rage_personas"]) >= MIN_GRUPO else texto_suprimido(len(c["rage_personas"])),
            ]
        )

    una_sesion = sum(1 for u in usuarios if recuerdame_analytics._entero(u.get("sesiones")) <= 1)
    top_rage = [fila for fila in filas_rage if fila[0] != ETIQUETAS_CATEGORIA[recuerdame_analytics.CATEGORIA_OTRA]]
    if len(con_rageclick) >= MIN_GRUPO and top_rage:
        titular = (
            f"{len(con_rageclick)} personas ({porcentaje(len(con_rageclick), n)}) tuvieron rageclicks; "
            f"la sección con más es {top_rage[0][0]}"
        )
    else:
        titular = f"{len(con_rageclick)} personas tuvieron rageclicks en la ventana"
    kpis = [
        _kpi("Personas con eventos", n, "PostHog, ventana de intervenciones"),
        _kpi("Personas con rageclick", len(con_rageclick), porcentaje_personas(len(con_rageclick), n)),
        _kpi(
            "Rageclicks totales",
            rageclicks_total if len(con_rageclick) >= MIN_GRUPO or not con_rageclick else texto_suprimido(len(con_rageclick)),
        ),
        _kpi("Personas con una sola sesión", una_sesion, porcentaje_personas(una_sesion, len(usuarios) or n)),
    ]
    lectura = (
        f"{len(con_rageclick)} de {n} personas tuvieron al menos un rageclick "
        "(clics repetidos que suelen indicar frustración). La tabla de acceso muestra cuántas personas llegaron a "
        "cada etapa y cuántas salidas de página se registraron; una salida no equivale por sí sola a abandono."
    )
    return _bloque(
        "friccion",
        ESTADO_OK,
        n,
        lectura,
        titular=titular,
        kpis=kpis,
        graficos=[
            _grafico(
                "Personas que llegaron a cada etapa de acceso",
                "barras_horizontales",
                [fila[0] for fila in filas_acceso],
                [fila[1] for fila in filas_acceso],
                "personas",
            )
        ],
        tablas=[
            _tabla(
                "Etapas de acceso",
                ["Etapa", "Personas", "Vistas", "Salidas de página", "Personas con rageclick"],
                filas_acceso,
            ),
            _tabla(
                "Rageclicks por sección",
                ["Sección", "Personas con rageclick", "Rageclicks"],
                filas_rage,
            ),
        ],
    )


# ---------------------------------------------------------------------------
# Intensidad y sesiones (PostHog: sesiones y clics autocapturados)
# ---------------------------------------------------------------------------

# Secciones con texto libre o nombres de terceros: no se listan sus textos de botón.
CATEGORIAS_SIN_TEXTO = ("companion", "feedback")
TOP_TEXTOS = 10
TOP_SECCIONES_LECTURA = 3


def _intensidad_por_rol(sesiones, rol_de):
    filas = []
    for rol in ("Participante", "Acompañante", "Sin determinar"):
        de_rol = [s for s in sesiones if rol_de[s["person_id"]] == rol]
        personas = {s["person_id"] for s in de_rol}
        if not personas:
            filas.append([rol, 0, SIN_DATO, SIN_DATO, SIN_DATO])
            continue
        if len(personas) < MIN_GRUPO:
            suprimido = texto_suprimido(len(personas))
            filas.append([rol, len(personas), suprimido, suprimido, suprimido])
            continue
        por_persona = Counter(s["person_id"] for s in de_rol)
        multi = [s for s in de_rol if s["duracion_seg"] > 0]
        filas.append(
            [
                rol,
                len(personas),
                texto_mediana(resumen_numerico(list(por_persona.values()))),
                texto_mediana(resumen_numerico([s["duracion_seg"] / 60 for s in multi]), " min"),
                texto_mediana(resumen_numerico([s["clics"] for s in de_rol])),
            ]
        )
    return filas


def _clics_por_seccion(clics):
    """Lista ``(sección, clics o None si está suprimido, personas)``, de mayor a menor."""
    por_categoria = defaultdict(lambda: {"clics": 0, "personas": set()})
    for c in clics:
        agregado = por_categoria[c["categoria"]]
        agregado["clics"] += c["clics"]
        agregado["personas"].add(c["person_id"])

    def orden(par):
        personas = len(par[1]["personas"])
        if personas < MIN_GRUPO:
            return (1, -personas)
        return (0, -par[1]["clics"])

    filas = []
    for categoria, agregado in sorted(por_categoria.items(), key=orden):
        personas = len(agregado["personas"])
        clics_visibles = agregado["clics"] if personas >= MIN_GRUPO else None
        filas.append((ETIQUETAS_CATEGORIA.get(categoria, categoria), clics_visibles, personas))
    return filas


def _textos_frecuentes(clics):
    por_texto = defaultdict(lambda: {"clics": 0, "personas": set()})
    for c in clics:
        if not c["texto"] or c["categoria"] in CATEGORIAS_SIN_TEXTO:
            continue
        agregado = por_texto[c["texto"]]
        agregado["clics"] += c["clics"]
        agregado["personas"].add(c["person_id"])
    visibles = [(texto, a) for texto, a in por_texto.items() if len(a["personas"]) >= MIN_GRUPO]
    visibles.sort(key=lambda par: -par[1]["clics"])
    return [[texto, a["clics"], len(a["personas"])] for texto, a in visibles[:TOP_TEXTOS]]


def _bloque_intensidad(datos):
    intensidad = datos.get("intensidad")
    if intensidad is None:
        return _sin_datos("intensidad", "No fue posible consultar sesiones y clics en PostHog en este momento.")
    sesiones = intensidad.get("sesiones") or []
    clics = intensidad.get("clics") or []
    if not sesiones:
        return _sin_datos("intensidad", "PostHog no devolvió sesiones de RecuérdaMe para la ventana.")

    personas = {s["person_id"] for s in sesiones}
    n = len(personas)
    indice = recuerdame_analytics.indice_usuarios_por_person_id(datos.get("usuarios"))
    rol_de = {pid: _rol_usuario(indice.get(pid) or {}) for pid in personas}

    multi = [s for s in sesiones if s["duracion_seg"] > 0]
    duracion = resumen_numerico([s["duracion_seg"] / 60 for s in multi])
    clics_sesion = resumen_numerico([s["clics"] for s in sesiones])
    un_evento = len(sesiones) - len(multi)
    total_clics = sum(c["clics"] for c in clics)
    clics_con_texto = sum(c["clics"] for c in clics if c["texto"])
    seccion = _clics_por_seccion(clics)
    secciones_top = [
        etiqueta
        for etiqueta, clics_visibles, _ in seccion
        if clics_visibles is not None and etiqueta != ETIQUETAS_CATEGORIA[recuerdame_analytics.CATEGORIA_OTRA]
    ]

    if duracion["suprimido"]:
        titular = f"{len(sesiones)} sesiones de {n} personas en la ventana"
    else:
        titular = (
            f"La sesión mediana dura {duracion['mediana']} min (con más de un evento); "
            f"{porcentaje(un_evento, len(sesiones))} de las sesiones es de un solo evento"
        )
    kpis = [
        _kpi("Sesiones con actividad", len(sesiones), f"de {n} personas"),
        _kpi("Duración mediana (más de un evento)", texto_mediana(duracion, " min"), f"{len(multi)} sesiones"),
        _kpi("Clics por sesión (mediana)", texto_mediana(clics_sesion), f"{total_clics} clics en total"),
        _kpi("Sesiones de un solo evento", porcentaje(un_evento, len(sesiones)), f"{un_evento} sesiones"),
    ]
    lectura = (
        f"{len(sesiones)} sesiones de {n} personas. Entre las sesiones con más de un evento, la duración mediana fue "
        f"{texto_mediana(duracion, ' min')}. La mediana de clics por sesión fue {texto_mediana(clics_sesion)}."
    )
    if secciones_top:
        lectura += " Secciones con más clics: " + ", ".join(secciones_top[:TOP_SECCIONES_LECTURA]) + "."

    graficos = []
    if seccion:
        graficos.append(
            _grafico(
                "Clics por sección",
                "barras_horizontales",
                [etiqueta for etiqueta, _, _ in seccion],
                [clics_visibles for _, clics_visibles, _ in seccion],
                "clics",
                destacados=[i for i, (_, clics_visibles, _) in enumerate(seccion[:3]) if clics_visibles is not None],
            )
        )

    notas = [
        "La duración es el tiempo entre el primer y el último evento de cada sesión; no incluye el tiempo "
        "de lectura posterior al último evento. Las sesiones de un solo evento tienen duración 0 y no entran "
        "en la mediana de duración.",
        f"Clics: eventos de autocaptura de PostHog. El texto del elemento existe en "
        f"{porcentaje(clics_con_texto, total_clics)} de los clics; el resto no tiene texto.",
        f"Textos: solo se listan botones con clics de al menos {MIN_GRUPO} personas. Se excluyen las "
        "secciones con texto libre o nombres de terceros.",
    ]
    return _bloque(
        "intensidad",
        ESTADO_OK,
        n,
        lectura,
        titular=titular,
        kpis=kpis,
        tablas=[
            _tabla(
                "Intensidad por rol",
                ["Rol", "Personas", "Sesiones por persona (mediana)", "Duración, más de un evento (mediana)", "Clics por sesión (mediana)"],
                _intensidad_por_rol(sesiones, rol_de),
            ),
            _tabla(
                "Clics por sección",
                ["Sección", "Clics", "Personas"],
                [[etiqueta, clics_visibles if clics_visibles is not None else texto_suprimido(personas_sec), personas_sec]
                 for etiqueta, clics_visibles, personas_sec in seccion],
                filtrable=True,
            ),
            _tabla(
                "Botones y enlaces más clicados",
                ["Texto del elemento", "Clics", "Personas"],
                _textos_frecuentes(clics),
                filtrable=True,
            ),
        ],
        graficos=graficos,
        notas=notas,
    )


# ---------------------------------------------------------------------------
# Bloques con API de RecuérdaMe (juego, acceso, módulos, asistencia)
# ---------------------------------------------------------------------------


def _parse_ts(valor):
    return recuerdame_analytics._parse_ts_bogota(valor)


def _sesiones_juego(activity_users):
    """Lista plana de sesiones con ``cuenta`` (índice estable) y campos normalizados."""
    filas = []
    for indice, usuario in enumerate(sorted(activity_users, key=lambda u: str(u.get("mongo_id") or ""))):
        for sesion in usuario.get("sessions") or []:
            inicio = _parse_ts(sesion.get("startDate"))
            duracion = int(_num(sesion.get("duration_seconds")))
            filas.append(
                {
                    "cuenta": indice,
                    "mongo_id": usuario.get("mongo_id") or "",
                    "inicio": inicio,
                    "juego": str(sesion.get("game_name") or "").strip(),
                    "game_id": str(sesion.get("gameId") or ""),
                    "duracion_seg": duracion,
                    "resultado": _num(sesion.get("result")),
                    "finalizada": bool(sesion.get("finished")),
                    "esperado_mes": int(_num(sesion.get("time_month_min_expected"))),
                    "ampliada": "game_name" in sesion,
                }
            )
    return filas


def _bloque_juego(datos):
    activity = datos.get("activity_users")
    if activity is None:
        return _pendiente("juego", "no se pudo consultar la API de actividad (configuración o conexión).")
    sesiones = _sesiones_juego(activity)
    n_cuentas = len(activity)
    if sesiones and not any(s["ampliada"] for s in sesiones):
        return _pendiente(
            "juego",
            "la API de actividad aún no entrega nombre del juego, duración y puntaje real.",
        )
    if not sesiones:
        return _bloque(
            "juego",
            ESTADO_PARCIAL,
            n_cuentas,
            f"La API no registró sesiones de juego para las {n_cuentas} cuentas vinculadas en la ventana.",
        )

    reales = [s for s in sesiones if s["finalizada"] and s["duracion_seg"] > 0]
    sin_finalizar = len(sesiones) - len(reales)
    cuentas_reales = {s["cuenta"] for s in reales}
    minutos_por_cuenta = defaultdict(float)
    for s in reales:
        minutos_por_cuenta[s["cuenta"]] += s["duracion_seg"] / 60.0
    minutos_total = sum(minutos_por_cuenta.values())

    inicio_v, fin_v = _ventana_dias(datos)
    meses = max((fin_v - inicio_v).days + 1, 1) / 30.4

    por_juego = defaultdict(list)
    for s in reales:
        por_juego[s["juego"] or "Sin nombre"].append(s)
    filas_juego = []
    for juego, lista in sorted(por_juego.items(), key=lambda par: -len(par[1])):
        personas = {s["cuenta"] for s in lista}
        minutos = sum(s["duracion_seg"] for s in lista) / 60.0
        esperado = max((s["esperado_mes"] for s in lista), default=0)
        con_puntaje = [s["resultado"] for s in lista if s["resultado"] > 0]
        if len(personas) < MIN_GRUPO:
            suprimido = texto_suprimido(len(personas))
            filas_juego.append([juego, len(lista), len(personas), suprimido, suprimido, esperado or SIN_DATO, suprimido])
            continue
        por_persona = defaultdict(float)
        for s in lista:
            por_persona[s["cuenta"]] += s["duracion_seg"] / 60.0
        if esperado:
            razones = [100.0 * (m / meses) / esperado for m in por_persona.values()]
            adherencia = texto_mediana(resumen_numerico(razones), "%")
        else:
            adherencia = SIN_DATO
        filas_juego.append(
            [
                juego,
                len(lista),
                len(personas),
                round(minutos, 1),
                round(statistics.mean(con_puntaje), 1) if con_puntaje else "sin puntaje",
                esperado or SIN_DATO,
                adherencia,
            ]
        )

    evolucion = _evolucion_puntaje(reales)
    if len(cuentas_reales) >= MIN_GRUPO:
        titular = (
            f"{len(cuentas_reales)} de {n_cuentas} cuentas jugaron en la ventana "
            f"y acumulan {round(minutos_total)} minutos"
        )
        if filas_juego and filas_juego[0][2] >= MIN_GRUPO and filas_juego[0][0] != "Sin nombre":
            titular += f"; {filas_juego[0][0]} es el juego más jugado"
    else:
        titular = f"{len(reales)} sesiones de juego con duración en la ventana"
    kpis = [
        _kpi("Cuentas vinculadas", n_cuentas),
        _kpi("Sesiones registradas", len(sesiones), f"{len(reales)} con duración; {sin_finalizar} sin finalizar o clic de entrada"),
        _kpi("Cuentas con sesión de juego", len(cuentas_reales), porcentaje_personas(len(cuentas_reales), n_cuentas)),
        _kpi("Minutos jugados (total)", round(minutos_total, 1)),
        _kpi(
            "Minutos por cuenta (mediana)",
            texto_mediana(resumen_numerico(list(minutos_por_cuenta.values()))),
            f"n = {len(minutos_por_cuenta)}",
        ),
        _kpi("Juegos distintos", len(por_juego)),
    ]
    lectura = (
        f"{len(sesiones)} sesiones registradas en {n_cuentas} cuentas: {len(reales)} con duración y "
        f"{sin_finalizar} sin finalizar o de clic de entrada. Los puntajes en 0 se excluyen del promedio."
    )
    tablas = [
        _tabla(
            "Sesiones con duración por juego",
            ["Juego", "Sesiones", "Cuentas", "Minutos", "Puntaje medio", "Esperado (min/mes)", "Minutos/mes vs esperado (mediana)"],
            filas_juego,
        )
    ]
    if evolucion:
        tablas.append(
            _tabla(
                "Cambio de puntaje (última menos primera sesión con puntaje)",
                ["Juego", "Cuentas con ≥2 sesiones con puntaje", "Cambio medio"],
                evolucion,
                nota="Descriptivo; no se interpreta como efecto de la intervención.",
            )
        )
    graficos = []
    if filas_juego:
        top_juegos = filas_juego[:8]
        graficos.append(
            _grafico(
                "Sesiones por juego (en color: el más jugado)",
                "barras_horizontales",
                [fila[0] for fila in top_juegos],
                [fila[1] for fila in top_juegos],
                "sesiones",
                destacados=[0],
            )
        )
    return _bloque(
        "juego", ESTADO_OK, n_cuentas, lectura, kpis=kpis, tablas=tablas, graficos=graficos, titular=titular
    )


def _evolucion_puntaje(reales):
    por_juego = defaultdict(lambda: defaultdict(list))
    for s in reales:
        if s["resultado"] > 0 and s["inicio"] is not None:
            por_juego[s["juego"] or "Sin nombre"][s["cuenta"]].append((s["inicio"], s["resultado"]))
    filas = []
    for juego, por_cuenta in sorted(por_juego.items()):
        cambios = []
        for lista in por_cuenta.values():
            if len(lista) >= 2:
                lista.sort()
                cambios.append(lista[-1][1] - lista[0][1])
        if not cambios:
            continue
        if len(cambios) < MIN_GRUPO:
            filas.append([juego, len(cambios), texto_suprimido(len(cambios))])
        else:
            filas.append([juego, len(cambios), round(statistics.mean(cambios), 1)])
    return filas


def _ventana_dias(datos):
    ventana = datos.get("ventana") or {}
    desde = _parse_dia(ventana.get("date_from") or date.today().isoformat())
    hasta = _parse_dia(ventana.get("date_to") or date.today().isoformat())
    return desde, hasta


def _bloque_acceso(datos):
    activity = datos.get("activity_users")
    if activity is None:
        return _pendiente("acceso", "no se pudo consultar la API de actividad (configuración o conexión).")
    n_cuentas = len(activity)

    logins = []
    for indice, usuario in enumerate(activity):
        for login in usuario.get("logins") or []:
            ts = _parse_ts((login or {}).get("timestamp"))
            if ts is None:
                continue
            metodo = str((login or {}).get("method") or "").strip().lower()
            logins.append({"cuenta": indice, "ts": ts, "metodo": metodo or "historico"})
    if not logins:
        return _bloque(
            "acceso",
            ESTADO_PARCIAL,
            n_cuentas,
            f"La API no registró ingresos con contraseña para las {n_cuentas} cuentas vinculadas en la ventana.",
        )

    cuentas = {l["cuenta"] for l in logins}
    dias_por_cuenta = defaultdict(set)
    for l in logins:
        dias_por_cuenta[l["cuenta"]].add(l["ts"].date())
    resumen_dias = resumen_numerico([len(v) for v in dias_por_cuenta.values()])

    suprimir = len(cuentas) < MIN_GRUPO
    por_dia_semana = Counter(l["ts"].weekday() for l in logins)
    por_hora = Counter(l["ts"].hour for l in logins)
    metodos = Counter(l["metodo"] for l in logins)
    etiquetas_metodo = {
        "password": "Contraseña",
        "facial": "Reconocimiento facial",
        "historico": "Sin método registrado (histórico, contraseña)",
    }

    def valor(c):
        return texto_suprimido(len(cuentas)) if suprimir else c

    filas_dia = [[DIAS_SEMANA[i], valor(por_dia_semana.get(i, 0))] for i in range(7)]
    # Solo las horas con ingresos (el gráfico muestra el día completo).
    filas_hora = [[f"{h:02d}:00", valor(por_hora[h])] for h in range(24) if por_hora.get(h)]
    filas_metodo = [[etiquetas_metodo.get(m, m), valor(c)] for m, c in sorted(metodos.items())]

    if suprimir:
        titular = f"{len(cuentas)} de {n_cuentas} cuentas ingresaron en la ventana"
    else:
        dia_top = max(range(7), key=lambda d: por_dia_semana.get(d, 0))
        hora_top = por_hora.most_common(1)[0][0]
        titular = (
            f"El día con más ingresos es el {DIAS_SEMANA[dia_top].lower()} y la hora más frecuente "
            f"es las {hora_top:02d}:00"
        )
    kpis = [
        _kpi("Cuentas vinculadas", n_cuentas),
        _kpi("Cuentas con ingreso", len(cuentas), porcentaje_personas(len(cuentas), n_cuentas)),
        _kpi("Ingresos totales", valor(len(logins))),
        _kpi("Días con ingreso por cuenta (mediana)", texto_mediana(resumen_dias), f"n = {len(dias_por_cuenta)}"),
    ]
    lectura = (
        f"{len(cuentas)} de {n_cuentas} cuentas vinculadas ingresaron al menos una vez. "
        "Los ingresos por reconocimiento facial solo se registran desde su despliegue, por lo que el histórico "
        "describe únicamente ingresos con contraseña."
    )
    graficos = []
    if not suprimir:
        graficos.append(
            _grafico(
                "Ingresos por hora del día (en color: la hora más frecuente)",
                "barras_verticales",
                [f"{h:02d}" for h in range(24)],
                [por_hora.get(h, 0) for h in range(24)],
                "ingresos",
                destacados=[por_hora.most_common(1)[0][0]],
            )
        )
    return _bloque(
        "acceso",
        ESTADO_PARCIAL,
        n_cuentas,
        lectura,
        titular=titular,
        kpis=kpis,
        tablas=[
            _tabla("Ingresos por día de la semana", ["Día", "Ingresos"], filas_dia),
            _tabla("Ingresos por hora", ["Hora", "Ingresos"], filas_hora),
            _tabla("Método de ingreso", ["Método", "Ingresos"], filas_metodo),
        ],
        graficos=graficos,
        notas=["Los ingresos por reconocimiento facial no existen en el histórico previo al despliegue."],
    )


def _bloque_modulos(datos):
    formularios = datos.get("formularios")
    activity = datos.get("activity_users")
    if formularios is None or activity is None:
        return _pendiente("modulos", "el endpoint de formularios de RecuérdaMe no respondió o aún no está desplegado.")
    n_cuentas = len(activity)
    por_usuario = {str(u.get("user_id")): u for u in formularios.get("users") or []}

    filas = []
    for form_id, etiqueta in FORMULARIOS.items():
        cuentas = set()
        respuestas = 0
        con_contenido = 0
        for user_id, usuario in por_usuario.items():
            for respuesta in usuario.get("form_answers") or []:
                if int(_num(respuesta.get("form_id"), -1)) != form_id:
                    continue
                respuestas += 1
                cuentas.add(user_id)
                if int(_num(respuesta.get("answered_fields"))) > 0:
                    con_contenido += 1
        filas.append(
            [
                etiqueta,
                len(cuentas),
                porcentaje_personas(len(cuentas), n_cuentas),
                respuestas if (not cuentas or len(cuentas) >= MIN_GRUPO) else texto_suprimido(len(cuentas)),
                con_contenido if (not cuentas or len(cuentas) >= MIN_GRUPO) else texto_suprimido(len(cuentas)),
            ]
        )
    mas_respondido = max(filas, key=lambda fila: fila[1])
    if mas_respondido[1]:
        titular = f"{mas_respondido[0]} es el formulario más respondido: {mas_respondido[1]} de {n_cuentas} cuentas"
    else:
        titular = "Ningún formulario tiene respuestas en la ventana"
    lectura = (
        f"Se consultaron {n_cuentas} cuentas vinculadas. La tabla muestra, por formulario, cuántas cuentas "
        "tienen al menos una respuesta y cuántas respuestas traen campos con contenido."
    )
    return _bloque(
        "modulos",
        ESTADO_OK,
        n_cuentas,
        lectura,
        titular=titular,
        tablas=[
            _tabla(
                "Respuestas por formulario",
                ["Formulario", "Cuentas con respuesta", "% de cuentas", "Respuestas", "Respuestas con contenido"],
                filas,
            )
        ],
    )


def _bloque_asistencia(datos):
    formularios = datos.get("formularios")
    activity = datos.get("activity_users")
    if formularios is None or activity is None:
        return _pendiente("asistencia", "el endpoint de formularios de RecuérdaMe no respondió o aún no está desplegado.")
    n_cuentas = len(activity)

    asistio = {}
    inscripciones = 0
    asistidas = 0
    for usuario in formularios.get("users") or []:
        user_id = str(usuario.get("user_id"))
        enrolls = usuario.get("event_enrolls") or []
        inscripciones += len(enrolls)
        n_asistidas = sum(1 for e in enrolls if e.get("attended"))
        asistidas += n_asistidas
        if enrolls:
            asistio[user_id] = n_asistidas > 0

    adherencia_por_mongo = {}
    for p in _pacientes_atribuibles(datos):
        if p.get("mongo_id") and p.get("adherencia_pct") != "":
            adherencia_por_mongo[p["mongo_id"]] = _num(p["adherencia_pct"])
    asistentes = [adherencia_por_mongo[m] for m, a in asistio.items() if a and m in adherencia_por_mongo]
    no_asistentes = [adherencia_por_mongo[m] for m, a in asistio.items() if not a and m in adherencia_por_mongo]

    kpis = [
        _kpi("Cuentas con inscripción", len(asistio), porcentaje_personas(len(asistio), n_cuentas)),
        _kpi("Inscripciones", inscripciones if (not asistio or len(asistio) >= MIN_GRUPO) else texto_suprimido(len(asistio))),
        _kpi(
            "Asistencias registradas",
            asistidas if (not asistio or len(asistio) >= MIN_GRUPO) else texto_suprimido(len(asistio)),
            porcentaje(asistidas, inscripciones) if len(asistio) >= MIN_GRUPO else "",
        ),
    ]
    filas = [
        ["Asistió a al menos un evento", len(asistentes), texto_mediana(resumen_numerico(asistentes), "%")],
        ["No asistió", len(no_asistentes), texto_mediana(resumen_numerico(no_asistentes), "%")],
    ]
    if len(asistentes) >= MIN_GRUPO and len(no_asistentes) >= MIN_GRUPO:
        titular = (
            f"Quienes asistieron a eventos tienen adherencia mediana de "
            f"{resumen_numerico(asistentes)['mediana']}%, frente a "
            f"{resumen_numerico(no_asistentes)['mediana']}% de quienes no asistieron"
        )
    elif not asistio:
        titular = f"Ninguna de las {n_cuentas} cuentas tiene inscripciones a eventos en la API"
    else:
        titular = f"{len(asistio)} de {n_cuentas} cuentas tienen inscripciones a eventos"
    lectura = (
        f"{len(asistio)} de {n_cuentas} cuentas vinculadas tienen inscripciones a eventos. "
        "La comparación de adherencia usa solo cuentas con vínculo individual de alta confianza y se suprime "
        "cuando un grupo tiene menos de 5 personas."
    )
    return _bloque(
        "asistencia",
        ESTADO_OK,
        n_cuentas,
        lectura,
        titular=titular,
        kpis=kpis,
        tablas=[
            _tabla(
                "Adherencia PostHog según asistencia a eventos",
                ["Grupo", "Personas", "Adherencia (mediana, p25–p75)"],
                filas,
                nota="Descripción; la asistencia y el uso pueden tener causas comunes.",
            )
        ],
    )


# ---------------------------------------------------------------------------
# Cruce clínico: anosognosia y calidad de datos
# ---------------------------------------------------------------------------


def _pacientes_atribuibles(datos):
    cruce = datos.get("cruce") or {}
    return [
        p
        for p in cruce.get("pacientes") or []
        if p.get("match_scope") == "paciente"
        and p.get("match_confianza") == "alta"
        and p.get("atribuible") == "sí"
    ]


def _bloque_anosognosia(datos):
    conciencia = datos.get("conciencia") or {}
    cruce = datos.get("cruce") or {}
    pacientes = cruce.get("pacientes") or []
    if not conciencia:
        return _sin_datos("anosognosia", "No hay pacientes con ambos AQD (acompañante y participante) en la misma visita.")

    grupos = {"CON": [], "SIN": []}
    totales = Counter()
    for p in pacientes:
        grupo = conciencia.get(p.get("paciente_id"))
        if grupo in grupos:
            totales[grupo] += 1
    atribuibles = {p["paciente_id"]: p for p in _pacientes_atribuibles(datos)}
    for paciente_id, p in atribuibles.items():
        grupo = conciencia.get(paciente_id)
        if grupo in grupos:
            grupos[grupo].append(p)

    etiquetas = {"CON": "Con conciencia de enfermedad", "SIN": "Sin conciencia de enfermedad"}
    filas = []
    for clave in ("CON", "SIN"):
        lista = grupos[clave]
        filas.append(
            [
                etiquetas[clave],
                totales[clave],
                len(lista),
                texto_mediana(resumen_numerico([_num(p["adherencia_pct"]) for p in lista]), "%"),
                texto_mediana(resumen_numerico([_num(p["sesiones_posthog"]) for p in lista])),
                texto_mediana(resumen_numerico([_num(p["dias_con_login"]) for p in lista if p["dias_con_login"] != ""])),
            ]
        )
    res_con = resumen_numerico([_num(p["adherencia_pct"]) for p in grupos["CON"]])
    res_sin = resumen_numerico([_num(p["adherencia_pct"]) for p in grupos["SIN"]])
    if not res_con["suprimido"] and not res_sin["suprimido"]:
        titular = (
            f"Adherencia mediana de {res_con['mediana']}% con conciencia de enfermedad "
            f"y {res_sin['mediana']}% sin ella (descriptivo)"
        )
    elif not grupos["CON"] and not grupos["SIN"]:
        titular = "Ningún paciente con AQD tiene vínculo individual de alta confianza en la ventana"
    else:
        titular = (
            f"{len(grupos['CON'])} pacientes con conciencia y {len(grupos['SIN'])} sin conciencia "
            "tienen vínculo individual: son grupos muy pequeños para comparar"
        )
    lectura = (
        "Comparación descriptiva por grupo de conciencia de enfermedad (AQD, diferencia acompañante − participante). "
        "Solo cuentan personas con vínculo individual de alta confianza; las métricas de grupos con menos de "
        f"{MIN_GRUPO} personas se ocultan y se muestra solo su n. No se interpreta como efecto ni como diagnóstico."
    )
    return _bloque(
        "anosognosia",
        ESTADO_OK,
        sum(totales.values()),
        lectura,
        titular=titular,
        tablas=[
            _tabla(
                "Uso por grupo de conciencia de enfermedad (AQD)",
                ["Grupo", "Pacientes con AQD", "Con vínculo individual", "Adherencia PostHog", "Sesiones PostHog", "Días con ingreso"],
                filas,
            )
        ],
    )


def _bloque_calidad(datos):
    cruce = datos.get("cruce") or {}
    filas_cruce = cruce.get("filas") or []
    total = len(filas_cruce)
    if not total:
        return _sin_datos("calidad", "No hay sesiones del examen de intervención en la ventana.")

    por_scope = Counter(f.get("match_scope") or "ninguno" for f in filas_cruce)
    por_origen = Counter(f.get("match_origen") or "ninguno" for f in filas_cruce)
    por_confianza = Counter(f.get("match_confianza") or "sin confianza" for f in filas_cruce)
    con_rm = sum(1 for f in filas_cruce if f.get("match_recuerdame") == "sí")

    etiquetas_scope = {"paciente": "Paciente (vínculo individual)", "franja": "Franja (grupo)", "ninguno": "Sin vínculo"}
    filas_scope = [[etiquetas_scope.get(k, k), v, porcentaje(v, total)] for k, v in sorted(por_scope.items())]
    filas_origen = [[k, v, porcentaje(v, total)] for k, v in sorted(por_origen.items())]
    filas_confianza = [[k, v, porcentaje(v, total)] for k, v in sorted(por_confianza.items())]

    kpis = [
        _kpi("Sesiones de intervención", total),
        _kpi("Con vínculo individual", por_scope.get("paciente", 0), porcentaje(por_scope.get("paciente", 0), total)),
        _kpi("Solo por franja (grupo)", por_scope.get("franja", 0), porcentaje(por_scope.get("franja", 0), total)),
        _kpi("Con cuenta RecuérdaMe", con_rm, porcentaje(con_rm, total)),
    ]
    n_paciente = por_scope.get("paciente", 0)
    n_franja = por_scope.get("franja", 0)
    if n_paciente == 0:
        titular = (
            f"Ninguna de las {total} sesiones de intervención tiene vínculo individual con PostHog; "
            f"{n_franja} solo se cruzan por franja horaria"
        )
    else:
        titular = (
            f"{porcentaje(n_paciente, total)} de las {total} sesiones de intervención "
            "tiene vínculo individual con PostHog"
        )
    lectura = (
        f"De {total} sesiones de intervención, {por_scope.get('paciente', 0)} ({porcentaje(por_scope.get('paciente', 0), total)}) "
        f"se vincularon individualmente con PostHog y {con_rm} ({porcentaje(con_rm, total)}) con una cuenta de RecuérdaMe."
    )
    return _bloque(
        "calidad",
        ESTADO_OK,
        total,
        lectura,
        titular=titular,
        kpis=kpis,
        graficos=[
            _grafico(
                "Sesiones por ámbito del vínculo",
                "barras_horizontales",
                [fila[0] for fila in filas_scope],
                [fila[1] for fila in filas_scope],
                "sesiones",
            )
        ],
        tablas=[
            _tabla("Ámbito del vínculo", ["Ámbito", "Sesiones", "Porcentaje"], filas_scope),
            _tabla("Origen del vínculo", ["Origen", "Sesiones", "Porcentaje"], filas_origen),
            _tabla("Confianza del vínculo", ["Confianza", "Sesiones", "Porcentaje"], filas_confianza),
        ],
    )


# ---------------------------------------------------------------------------
# Tablas restringidas para el CSV
# ---------------------------------------------------------------------------


def _tablas_csv(datos):
    """Tablas del CSV restringido (único lugar con ``person_id``)."""
    usuarios_por_pid = recuerdame_analytics.indice_usuarios_por_person_id(datos.get("usuarios"))
    conciencia = datos.get("conciencia") or {}
    secciones = list(recuerdame_analytics.SECCIONES)

    columnas_pacientes = [
        "ID persona PostHog",
        "Origen vínculo",
        "Confianza vínculo",
        "Grupo AQD",
        "Adherencia (%)",
        "Sesiones PostHog",
        "Vistas PostHog",
        "Rol aproximado",
        "Dispositivo",
        "Ingresos en ventana",
        "Días con ingreso",
        "Sesiones de juego",
        "Intervenciones con ingreso en horario",
    ] + [f"Vistas: {recuerdame_analytics.SECCIONES[s]}" for s in secciones]
    pacientes = []
    for p in _pacientes_atribuibles(datos):
        usuario = usuarios_por_pid.get(p.get("person_id")) or {}
        grupo = conciencia.get(p.get("paciente_id"), "")
        pacientes.append(
            [
                p.get("person_id", ""),
                p.get("match_origen", ""),
                p.get("match_confianza", ""),
                {"CON": "Con conciencia", "SIN": "Sin conciencia"}.get(grupo, ""),
                p.get("adherencia_pct", ""),
                p.get("sesiones_posthog", ""),
                p.get("pageviews_posthog", ""),
                p.get("rol_aproximado", ""),
                p.get("dispositivo_principal", ""),
                p.get("logins_en_ventana", ""),
                p.get("dias_con_login", ""),
                p.get("sesiones_juego", ""),
                p.get("sesiones_login_horario", ""),
            ]
            + [recuerdame_analytics._entero(usuario.get(f"vistas_{s}")) for s in secciones]
        )

    columnas_franjas = [
        "Fecha",
        "Hora inicio",
        "Hora final",
        "Pacientes en franja",
        "Personas PostHog en franja",
        "Ámbito",
        "Origen",
        "Confianza",
        "Atribuible",
        "IDs persona candidatos",
    ]
    franjas = [
        [
            f.get("fecha", ""),
            f.get("hora_inicio", ""),
            f.get("hora_final", ""),
            f.get("n_pacientes", ""),
            f.get("n_personas", ""),
            f.get("match_scope", ""),
            f.get("match_origen", ""),
            f.get("match_confianza", ""),
            f.get("atribuible", ""),
            f.get("person_ids_txt", ""),
        ]
        for f in (datos.get("cruce") or {}).get("franjas") or []
    ]

    person_por_mongo = {
        p["mongo_id"]: p.get("person_id", "")
        for p in _pacientes_atribuibles(datos)
        if p.get("mongo_id")
    }
    columnas_juego = [
        "Cuenta",
        "ID persona PostHog",
        "Fecha y hora de inicio",
        "Juego",
        "Duración (s)",
        "Puntaje",
        "Finalizada",
        "Esperado (min/mes)",
    ]
    juego = []
    for s in _sesiones_juego(datos.get("activity_users") or []):
        juego.append(
            [
                f"C{s['cuenta'] + 1:03d}",
                person_por_mongo.get(s["mongo_id"], ""),
                s["inicio"].strftime("%Y-%m-%d %H:%M") if s["inicio"] else "",
                s["juego"],
                s["duracion_seg"],
                s["resultado"],
                "sí" if s["finalizada"] else "no",
                s["esperado_mes"],
            ]
        )

    return {
        "pacientes": {"columnas": columnas_pacientes, "filas": pacientes},
        "franjas": {"columnas": columnas_franjas, "filas": franjas},
        "sesiones_juego": {"columnas": columnas_juego, "filas": juego},
    }


# ---------------------------------------------------------------------------
# API pública
# ---------------------------------------------------------------------------


def calcular_informe(datos):
    """Función pura: insumos ya consultados → informe (bloques, CSV)."""
    constructores = (
        _bloque_adopcion,
        _bloque_navegacion,
        _bloque_tendencia,
        _bloque_friccion,
        _bloque_intensidad,
        _bloque_juego,
        _bloque_acceso,
        _bloque_modulos,
        _bloque_asistencia,
        _bloque_anosognosia,
        _bloque_calidad,
    )
    bloques = [construir(datos) for construir in constructores]
    ventana = datos.get("ventana") or {}
    fechas = ventana.get("fechas_intervencion") or []
    cruce = datos.get("cruce") or {}
    resumen = [
        _kpi("Ventana de intervenciones", f"{ventana.get('inicio', SIN_DATO)} a {ventana.get('fin', SIN_DATO)}"),
        _kpi("Fechas de intervención", len(fechas)),
        _kpi("Personas con actividad (PostHog)", len(datos.get("usuarios") or [])),
        _kpi("Pacientes en el examen", (cruce.get("kpis") or {}).get("pacientes", SIN_DATO)),
    ]
    titulares = [
        {"clave": b["clave"], "numero": b["numero"], "titulo": b["titulo"], "titular": b["titular"]}
        for b in bloques
        if b["estado"] != ESTADO_SIN_DATOS
    ]
    return {
        "ventana": ventana,
        "resumen": resumen,
        "titulares": titulares,
        "bloques": bloques,
        "errores": list(datos.get("errores") or []),
        "generado": datos.get("generado") or datetime.now(ZONA).strftime("%Y-%m-%d %H:%M"),
        "min_grupo": MIN_GRUPO,
        "csv": _tablas_csv(datos),
    }


def conciencia_por_paciente(paciente_ids):
    """``paciente_id`` → ``"CON"``/``"SIN"`` según el AQD más reciente con ambos formularios.

    Solo considera visitas con AQD de acompañante y de participante a la vez
    (misma regla que la vista y el CSV de proyectos).
    """
    ids = sorted({i for i in paciente_ids if i})
    if not ids:
        return {}
    visitas = (
        Visita.objects.filter(
            paciente_id__in=ids,
            visita_examenes__aqdcuidadorresult_resultado__isnull=False,
        )
        .distinct()
        .order_by("-id")
    )
    salida = {}
    for visita in visitas:
        if visita.paciente_id in salida:
            continue
        resultado = resolver_aqd_anosognosia_visita(visita)
        if not resultado:
            continue
        salida[visita.paciente_id] = (
            "SIN" if resultado["interpretacion"].startswith("SIN") else "CON"
        )
    return salida


def generar_informe(date_from=None, date_to=None):
    """Consulta PostHog, la API de RecuérdaMe y el cruce clínico, y calcula el informe."""
    errores = []
    cruce = recuerdame_anosognosia_cruce.construir_cruce(date_from, date_to)
    if cruce.get("error_posthog"):
        errores.append(cruce["error_posthog"])

    fechas = cruce.get("fechas_intervencion") or []
    ventana_posthog = (cruce["date_from"], cruce["date_to"])

    uso_categoria = None
    uso_intervencion = None
    try:
        uso_categoria = recuerdame_analytics.obtener_uso_por_categoria(*ventana_posthog)
        uso_intervencion = recuerdame_analytics.obtener_uso_en_intervenciones(*ventana_posthog, fechas)
    except recuerdame_analytics.RecuerdameAnalyticsError as exc:
        errores.append(str(exc))

    intensidad = None
    try:
        intensidad = recuerdame_analytics.obtener_intensidad(*ventana_posthog)
    except recuerdame_analytics.RecuerdameAnalyticsError as exc:
        errores.append(str(exc))

    activity_users = None
    if not cruce.get("error_activity"):
        activity_users = cruce.get("activity_users") or []
    elif recuerdame_activity_api.configurado():
        errores.append(cruce["error_activity"])

    formularios = None
    if activity_users:
        mongo_ids = [u.get("mongo_id") for u in activity_users if u.get("mongo_id")]
        try:
            formularios = recuerdame_activity_api.consultar_formularios(mongo_ids, *ventana_posthog)
        except recuerdame_activity_api.RecuerdameActivityError as exc:
            errores.append(str(exc))

    conciencia = conciencia_por_paciente(p["paciente_id"] for p in cruce.get("pacientes") or [])

    datos = {
        "ventana": {
            "date_from": cruce["date_from"],
            "date_to": cruce["date_to"],
            "inicio": fechas[0] if fechas else SIN_DATO,
            "fin": fechas[-1] if fechas else SIN_DATO,
            "fechas_intervencion": fechas,
        },
        "usuarios": cruce.get("usuarios_posthog") or [],
        "dau": cruce.get("dau") or {},
        "cruce": cruce,
        "uso_categoria": uso_categoria,
        "uso_intervencion": uso_intervencion,
        "intensidad": intensidad,
        "activity_users": activity_users,
        "formularios": formularios,
        "conciencia": conciencia,
        "errores": sorted(set(errores)),
    }
    return calcular_informe(datos)
