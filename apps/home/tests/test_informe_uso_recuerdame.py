# -*- encoding: utf-8 -*-
"""Pruebas del informe de uso y biomarcadores de RecuérdaMe (sin base de datos)."""
from types import SimpleNamespace
from unittest import mock

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from apps.home import views
from apps.home.services import informe_uso_render, recuerdame_informe_uso as informe_uso
from apps.home.services.recuerdame_analytics import SECCIONES

CLAVES_PREGUNTAS = [
    "adopcion",
    "navegacion",
    "tendencia",
    "friccion",
    "intensidad",
    "juego",
    "acceso",
    "modulos",
    "asistencia",
    "anosognosia",
    "calidad",
]

NOMBRE_SENSIBLE = "Pedro Pérez Reservado"
CORREO_SENSIBLE = "pedro.perez@example.com"
DOCUMENTO_SENSIBLE = "1234567890"


def _usuarios(n=8):
    usuarios = []
    for i in range(n):
        fila = {
            "person_id": f"persona-{i}",
            "email": CORREO_SENSIBLE if i == 0 else "",
            "nombre": NOMBRE_SENSIBLE if i == 0 else "",
            "adherencia": 0.1 * (i + 1),
            "dias_activos": 3 + i,
            "sesiones": 1 + i,
            "pageviews": 10 + i,
            "rol_aproximado": "participante" if i < 6 else "acompanante",
            "dispositivo_principal": "mobile",
        }
        for clave in SECCIONES:
            fila[f"vistas_{clave}"] = i if clave == "poli_juego" else 0
        usuarios.append(fila)
    return usuarios


def _paciente(paciente_id, scope="paciente", confianza="alta", atribuible="sí"):
    return {
        "paciente_id": paciente_id,
        "documento": DOCUMENTO_SENSIBLE,
        "nombre": NOMBRE_SENSIBLE,
        "correo": CORREO_SENSIBLE,
        "person_id": f"persona-{paciente_id}",
        "mongo_id": f"mongo-{paciente_id}",
        "match_scope": scope,
        "match_origen": "email",
        "match_confianza": confianza,
        "atribuible": atribuible,
        "adherencia_pct": 20.0 + paciente_id,
        "sesiones_posthog": 3 + paciente_id,
        "pageviews_posthog": 12,
        "dias_con_login": 2 + paciente_id,
        "rol_aproximado": "Participante",
        "dispositivo_principal": "Celular",
        "logins_en_ventana": 4,
        "sesiones_juego": 2,
        "sesiones_login_horario": 1,
    }


def _activity_users(n=6, ampliada=True):
    usuarios = []
    for i in range(n):
        sesion_real = {
            "startDate": f"2026-07-0{i + 1}T10:00:00Z",
            "finalDate": f"2026-07-0{i + 1}T10:10:00Z",
            "gameId": "g1",
            "result": 50 + i,
        }
        sesion_clic = {
            "startDate": f"2026-07-0{i + 1}T11:00:00Z",
            "finalDate": f"2026-07-0{i + 1}T11:00:00Z",
            "gameId": "externo",
            "result": 0,
        }
        if ampliada:
            sesion_real.update(
                {"game_name": "Memoria", "time_month_min_expected": 120, "duration_seconds": 600, "finished": True}
            )
            sesion_clic.update(
                {"game_name": "MindStreng", "time_month_min_expected": 0, "duration_seconds": 0, "finished": False}
            )
        usuarios.append(
            {
                "mongo_id": f"mongo-{i}",
                "email": CORREO_SENSIBLE,
                "nombre": NOMBRE_SENSIBLE,
                "logins": [
                    {"timestamp": f"2026-07-0{i + 1}T14:00:00Z", "ip": "1.1.1.1", "method": ""},
                    {"timestamp": f"2026-07-0{i + 1}T20:00:00Z", "ip": "1.1.1.1", "method": "facial"},
                ],
                "sessions": [sesion_real, sesion_clic],
            }
        )
    return usuarios


def _formularios(n=6):
    usuarios = []
    for i in range(n):
        usuarios.append(
            {
                "user_id": f"mongo-{i}",
                "form_answers": [
                    {"form_id": 1001, "answered_fields": 3, "total_fields": 4},
                    {"form_id": 1013, "answered_fields": 0, "total_fields": 2},
                ],
                "event_enrolls": [{"event_id": 1, "attended": i % 2 == 0}],
            }
        )
    return {"users": usuarios}


def _intensidad():
    sesiones = []
    for i in range(8):
        sesiones.append({"person_id": f"persona-{i}", "duracion_seg": 300 + 60 * i, "vistas": 3, "clics": 10 + i})
        sesiones.append({"person_id": f"persona-{i}", "duracion_seg": 0, "vistas": 1, "clics": 0})
    clics = [
        {"person_id": f"persona-{i}", "categoria": "poli_juego", "texto": "Jugar ahora", "clics": 4}
        for i in range(8)
    ] + [
        {"person_id": "persona-0", "categoria": "companion", "texto": "Nombre de familiar", "clics": 3},
        {"person_id": "persona-1", "categoria": "login", "texto": "Iniciar sesión", "clics": 5},
        {"person_id": "persona-2", "categoria": "login", "texto": "Iniciar sesión", "clics": 5},
        {"person_id": "persona-0", "categoria": "login", "texto": "", "clics": 2},
        {"person_id": "persona-3", "categoria": "recuperacion", "texto": "Botón poco usado", "clics": 1},
    ]
    return {"sesiones": sesiones, "clics": clics}


def _datos(**extra):
    filas = [
        {"match_scope": "paciente", "match_origen": "email", "match_confianza": "alta", "match_recuerdame": "sí"},
        {"match_scope": "franja", "match_origen": "horario_grupo", "match_confianza": "media", "match_recuerdame": "no"},
        {"match_scope": "ninguno", "match_origen": "ninguno", "match_confianza": "", "match_recuerdame": "no"},
    ]
    uso_categoria = [
        {"person_id": f"persona-{i}", "categoria": "login", "hora": None, "vistas": 2, "rageclicks": 1 if i < 6 else 0, "salidas": 1, "sesiones": 1}
        for i in range(8)
    ] + [
        {"person_id": f"persona-{i}", "categoria": "poli_juego", "hora": None, "vistas": 5, "rageclicks": 0, "salidas": 0, "sesiones": 2}
        for i in range(8)
    ]
    uso_intervencion = [
        {"person_id": f"persona-{i}", "categoria": "poli_juego", "hora": 10, "vistas": 3, "rageclicks": 0, "salidas": 0, "sesiones": 1}
        for i in range(6)
    ] + [{"person_id": "persona-0", "categoria": "login", "hora": 22, "vistas": 1, "rageclicks": 0, "salidas": 0, "sesiones": 1}]
    datos = {
        "ventana": {
            "date_from": "2026-06-07",
            "date_to": "2026-09-30",
            "inicio": "2026-06-08",
            "fin": "2026-09-29",
            "fechas_intervencion": ["2026-06-08", "2026-06-15", "2026-06-22"],
        },
        "usuarios": _usuarios(),
        "dau": {"2026-06-08": 4, "2026-06-09": 2, "2026-06-15": 5, "2026-06-22": 6},
        "cruce": {
            "kpis": {"pacientes": 7},
            "filas": filas,
            "franjas": [
                {
                    "fecha": "2026-06-08",
                    "hora_inicio": "10:00",
                    "hora_final": "11:00",
                    "n_pacientes": 3,
                    "n_personas": 2,
                    "match_scope": "franja",
                    "match_origen": "horario_grupo",
                    "match_confianza": "media",
                    "atribuible": "no",
                    "person_ids_txt": "persona-1,persona-2",
                }
            ],
            "pacientes": [_paciente(i) for i in range(7)] + [_paciente(9, scope="franja", confianza="media", atribuible="no")],
        },
        "uso_categoria": uso_categoria,
        "uso_intervencion": uso_intervencion,
        "intensidad": _intensidad(),
        "activity_users": _activity_users(),
        "formularios": _formularios(),
        "conciencia": {0: "CON", 1: "CON", 2: "CON", 3: "CON", 4: "CON", 5: "SIN", 6: "SIN"},
        "errores": [],
    }
    datos.update(extra)
    return datos


class SupresionTests(SimpleTestCase):
    def test_resumen_numerico_suprime_grupos_pequenos(self):
        self.assertTrue(informe_uso.resumen_numerico([1, 2, 3, 4])["suprimido"])
        resumen = informe_uso.resumen_numerico([1, 2, 3, 4, 5])
        self.assertFalse(resumen["suprimido"])
        self.assertEqual(resumen["mediana"], 3)

    def test_porcentaje_personas_muestra_solo_el_n_en_grupos_pequenos(self):
        self.assertEqual(informe_uso.porcentaje_personas(2, 10), "n = 2")
        self.assertEqual(informe_uso.porcentaje_personas(5, 10), "50.0%")

    def test_texto_mediana_suprimido_muestra_el_n(self):
        self.assertEqual(informe_uso.texto_mediana(informe_uso.resumen_numerico([1, 2, 3])), "n = 3")
        self.assertEqual(informe_uso.texto_suprimido(4), "n = 4")


class CalcularInformeTests(SimpleTestCase):
    def _bloques(self, datos):
        informe = informe_uso.calcular_informe(datos)
        return informe, {b["clave"]: b for b in informe["bloques"]}

    def test_trae_las_once_preguntas_con_estado_valido(self):
        informe, bloques = self._bloques(_datos())
        self.assertEqual([b["clave"] for b in informe["bloques"]], CLAVES_PREGUNTAS)
        for bloque in informe["bloques"]:
            self.assertIn(bloque["estado"], informe_uso.ETIQUETAS_ESTADO)
            self.assertTrue(bloque["pregunta"])
            self.assertTrue(
                bloque["tablas"] or bloque["kpis"] or bloque["lectura"],
                f"{bloque['clave']} sin datos ni marca",
            )

    def test_bloques_con_api_ampliada_quedan_disponibles(self):
        _, bloques = self._bloques(_datos())
        for clave in ("juego", "modulos", "asistencia", "adopcion", "friccion"):
            self.assertEqual(bloques[clave]["estado"], informe_uso.ESTADO_OK, clave)
        self.assertEqual(bloques["acceso"]["estado"], informe_uso.ESTADO_PARCIAL)

    def test_pendiente_de_api_cuando_no_hay_datos_ampliados(self):
        datos = _datos(activity_users=_activity_users(ampliada=False), formularios=None)
        _, bloques = self._bloques(datos)
        self.assertEqual(bloques["juego"]["estado"], informe_uso.ESTADO_PENDIENTE)
        self.assertEqual(bloques["modulos"]["estado"], informe_uso.ESTADO_PENDIENTE)
        self.assertEqual(bloques["asistencia"]["estado"], informe_uso.ESTADO_PENDIENTE)
        self.assertIn("Pendiente de API", bloques["modulos"]["lectura"])

    def test_pendiente_si_la_api_de_actividad_no_responde(self):
        _, bloques = self._bloques(_datos(activity_users=None, formularios=None))
        self.assertEqual(bloques["juego"]["estado"], informe_uso.ESTADO_PENDIENTE)
        self.assertEqual(bloques["acceso"]["estado"], informe_uso.ESTADO_PENDIENTE)

    def test_juego_separa_clic_de_entrada_de_sesiones_reales(self):
        _, bloques = self._bloques(_datos())
        kpis = {k["etiqueta"]: k for k in bloques["juego"]["kpis"]}
        self.assertEqual(kpis["Sesiones registradas"]["valor"], 12)
        self.assertIn("6 con duración", kpis["Sesiones registradas"]["detalle"])
        self.assertEqual(kpis["Minutos jugados (total)"]["valor"], 60.0)

    def test_acceso_distingue_metodo_y_historico(self):
        _, bloques = self._bloques(_datos())
        metodos = {fila[0]: fila[1] for fila in bloques["acceso"]["tablas"][2]["filas"]}
        self.assertEqual(metodos["Reconocimiento facial"], 6)
        self.assertEqual(metodos["Sin método registrado (histórico, contraseña)"], 6)

    def test_grupo_pequeno_de_anosognosia_se_suprime(self):
        _, bloques = self._bloques(_datos())
        filas = bloques["anosognosia"]["tablas"][0]["filas"]
        con, sin = filas
        # CON: 5 pacientes atribuibles → se muestra; SIN: 2 → se suprime.
        self.assertNotEqual(con[3], "n = 2")
        self.assertEqual(sin[3], "n = 2")
        self.assertEqual(sin[2], 2)

    def test_pocos_ingresos_se_suprimen(self):
        datos = _datos(activity_users=_activity_users(n=3))
        _, bloques = self._bloques(datos)
        filas_dia = bloques["acceso"]["tablas"][0]["filas"]
        self.assertTrue(all(f[1] == "n = 3" for f in filas_dia))

    def test_intensidad_muestra_secciones_y_textos_con_el_umbral_de_personas(self):
        _, bloques = self._bloques(_datos())
        bloque = bloques["intensidad"]
        self.assertEqual(bloque["estado"], informe_uso.ESTADO_OK)
        self.assertEqual(bloque["n"], 8)
        kpis = {k["etiqueta"]: k for k in bloque["kpis"]}
        self.assertEqual(kpis["Sesiones con actividad"]["valor"], 16)

        por_seccion = {f[0]: f for f in bloque["tablas"][1]["filas"]}
        etiqueta_juego = informe_uso.ETIQUETAS_CATEGORIA["poli_juego"]
        etiqueta_login = informe_uso.ETIQUETAS_CATEGORIA["login"]
        self.assertEqual(por_seccion[etiqueta_juego][1], 32)
        self.assertEqual(por_seccion[etiqueta_login][1:], ["n = 3", 3])

        textos = [f[0] for f in bloque["tablas"][2]["filas"]]
        self.assertIn("Jugar ahora", textos)
        self.assertNotIn("Iniciar sesión", textos)  # solo 2 personas
        self.assertNotIn("Nombre de familiar", textos)  # sección de texto libre excluida

    def test_intensidad_por_rol_suprime_grupos_pequenos(self):
        _, bloques = self._bloques(_datos())
        filas = {f[0]: f for f in bloques["intensidad"]["tablas"][0]["filas"]}
        self.assertEqual(filas["Acompañante"][1], 2)
        self.assertEqual(filas["Acompañante"][2:], ["n = 2", "n = 2", "n = 2"])
        self.assertFalse(str(filas["Participante"][2]).startswith("n = "))

    def test_intensidad_sin_datos_de_posthog_queda_sin_datos(self):
        _, bloques = self._bloques(_datos(intensidad=None))
        self.assertEqual(bloques["intensidad"]["estado"], informe_uso.ESTADO_SIN_DATOS)

    def test_intensidad_no_expone_person_id(self):
        _, bloques = self._bloques(_datos())
        self.assertNotIn("persona-", repr(bloques["intensidad"]))

    def test_calidad_resume_ambitos(self):
        _, bloques = self._bloques(_datos())
        ambitos = {f[0]: f[1] for f in bloques["calidad"]["tablas"][0]["filas"]}
        self.assertEqual(ambitos["Paciente (vínculo individual)"], 1)
        self.assertEqual(ambitos["Franja (grupo)"], 1)
        self.assertEqual(bloques["calidad"]["n"], 3)

    def test_cada_bloque_con_datos_tiene_titular_propio(self):
        informe, bloques = self._bloques(_datos())
        for clave, bloque in bloques.items():
            if bloque["estado"] in (informe_uso.ESTADO_PENDIENTE, informe_uso.ESTADO_SIN_DATOS):
                continue
            self.assertTrue(bloque["titular"], clave)
            self.assertNotEqual(bloque["titular"], bloque["titulo"], clave)
            self.assertRegex(bloque["numero"], r"^\d{2}$")

    def test_lista_de_titulares_excluye_bloques_sin_datos(self):
        datos = _datos(intensidad=None)
        informe, _ = self._bloques(datos)
        claves = [t["clave"] for t in informe["titulares"]]
        self.assertNotIn("intensidad", claves)
        self.assertIn("adopcion", claves)

    def test_sin_inscripciones_el_titular_lo_dice_sin_contar_cero(self):
        datos = _datos(formularios={"users": []})
        _, bloques = self._bloques(datos)
        self.assertTrue(bloques["asistencia"]["titular"].startswith("Ninguna de las"))

    def test_sin_vinculo_individual_calidad_y_anosognosia_lo_dicen(self):
        datos = _datos()
        for fila in datos["cruce"]["filas"]:
            fila["match_scope"] = "franja"
        datos["cruce"]["pacientes"] = []
        _, bloques = self._bloques(datos)
        self.assertTrue(bloques["calidad"]["titular"].startswith("Ninguna de las"))
        self.assertIn("solo se cruzan por franja", bloques["calidad"]["titular"])
        self.assertTrue(bloques["anosognosia"]["titular"].startswith("Ningún paciente"))

    def test_lenguaje_descriptivo_sin_causalidad(self):
        informe = informe_uso.calcular_informe(_datos())
        textos = [[b["lectura"] for b in informe["bloques"]]]
        plano = " ".join(" ".join(t) for t in textos).lower()
        for palabra in ("efecto de", "causa de", "diagnóstico de", "causó"):
            self.assertNotIn(palabra, plano)

    def test_bloques_no_contienen_datos_personales(self):
        informe = informe_uso.calcular_informe(_datos())
        plano = repr([{k: v for k, v in b.items()} for b in informe["bloques"]]) + repr(informe["resumen"])
        for dato in (NOMBRE_SENSIBLE, CORREO_SENSIBLE, DOCUMENTO_SENSIBLE):
            self.assertNotIn(dato, plano)

    def test_person_id_solo_en_tablas_csv(self):
        informe = informe_uso.calcular_informe(_datos())
        plano_bloques = repr(informe["bloques"])
        self.assertNotIn("persona-0", plano_bloques)
        self.assertIn("persona-0", repr(informe["csv"]))

    def test_csv_solo_incluye_pacientes_atribuibles(self):
        informe = informe_uso.calcular_informe(_datos())
        pacientes = informe["csv"]["pacientes"]["filas"]
        self.assertEqual(len(pacientes), 7)
        self.assertNotIn("persona-9", repr(pacientes))


class RenderTests(SimpleTestCase):
    def test_csv_con_bom_separador_y_proteccion_de_formulas(self):
        datos = _datos()
        datos["cruce"]["franjas"][0]["person_ids_txt"] = "=HYPERLINK(\"x\")"
        informe = informe_uso.calcular_informe(datos)
        contenido = informe_uso_render.construir_csv(informe)
        self.assertTrue(contenido.startswith("\ufeff"))
        self.assertIn(";", contenido)
        self.assertIn("'=HYPERLINK", contenido)
        self.assertNotIn(NOMBRE_SENSIBLE, contenido)
        self.assertNotIn(CORREO_SENSIBLE, contenido)

    def test_svg_escapa_texto_y_marca_suprimidos(self):
        svg = informe_uso_render.svg_barras_verticales(["<b>", "x"], [3, None])
        self.assertNotIn("<b>", svg)
        self.assertIn("&lt;b&gt;", svg)
        self.assertIn("–", svg)

    def test_html_del_pdf_tiene_membrete_propio_y_nota_de_privacidad(self):
        informe = informe_uso.calcular_informe(_datos())
        html = informe_uso_render.render_informe_html(informe)
        self.assertIn("INFORME DE USO Y BIOMARCADORES DIGITALES", html)
        self.assertNotIn("RESUMEN DIGITAL DE ATENCIÓN", html)
        self.assertNotIn("Límites de interpretación", html)
        self.assertIn("Regla de privacidad", html)
        for clave in CLAVES_PREGUNTAS:
            self.assertIn(f'id="bloque-{clave}"', html)
        for dato in (NOMBRE_SENSIBLE, CORREO_SENSIBLE, DOCUMENTO_SENSIBLE, "persona-0"):
            self.assertNotIn(dato, html)
        self.assertNotIn("{#", html)  # comentarios de Django multilínea se imprimen como texto

    def test_pdf_no_vacio(self):
        informe = informe_uso.calcular_informe(_datos())
        contenido = informe_uso_render.construir_pdf_informe(informe)
        self.assertIsNotNone(contenido)
        self.assertTrue(contenido.startswith(b"%PDF"))
        self.assertGreater(len(contenido), 1000)


class VistasTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.informe = informe_uso.calcular_informe(_datos())

    def _request(self, ruta, superusuario=True):
        request = self.factory.get(ruta)
        request.user = SimpleNamespace(is_authenticated=True, is_superuser=superusuario)
        request.session = {}
        request._messages = mock.MagicMock()
        return request

    def test_anonimo_es_redirigido(self):
        rutas = (
            "/estadisticas/informe-uso/",
            "/estadisticas/informe-uso.pdf",
            "/estadisticas/informe-uso.csv",
        )
        for ruta in rutas:
            respuesta = self.client.get(ruta)
            self.assertEqual(respuesta.status_code, 302, ruta)
            self.assertIn("/login/", respuesta["Location"])

    def test_no_superusuario_es_redirigido(self):
        request = self._request("/estadisticas/informe-uso.csv", superusuario=False)
        respuesta = views.informe_uso_csv(request)
        self.assertEqual(respuesta.status_code, 302)

    def test_csv_superusuario(self):
        request = self._request("/estadisticas/informe-uso.csv?date_from=2026-06-08&date_to=2026-09-29")
        with mock.patch.object(informe_uso, "generar_informe", return_value=self.informe) as generar:
            respuesta = views.informe_uso_csv(request)
        generar.assert_called_once_with("2026-06-08", "2026-09-29")
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn("text/csv", respuesta["Content-Type"])
        self.assertGreater(len(respuesta.content), 100)

    def test_pdf_superusuario(self):
        request = self._request("/estadisticas/informe-uso.pdf")
        with mock.patch.object(informe_uso, "generar_informe", return_value=self.informe):
            respuesta = views.informe_uso_pdf(request)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta["Content-Type"], "application/pdf")
        self.assertTrue(respuesta.content.startswith(b"%PDF"))

    def test_html_superusuario_muestra_las_once_preguntas(self):
        request = self._request("/estadisticas/informe-uso/")
        with mock.patch.object(informe_uso, "generar_informe", return_value=self.informe):
            with mock.patch("apps.home.views.analytics.render") as render:
                render.return_value = HttpResponse("ok")
                views.informe_uso(request)
        contexto = render.call_args[0][2]
        self.assertEqual([b["clave"] for b in contexto["informe"]["bloques"]], CLAVES_PREGUNTAS)
        self.assertTrue(all("svg" in g for b in contexto["informe"]["bloques"] for g in b["graficos"]))
        self.assertNotIn("csv", contexto["informe"])
        self.assertEqual([t["clave"] for t in contexto["informe"]["titulares"]], [
            t["clave"] for t in self.informe["titulares"]
        ])
