# -*- encoding: utf-8 -*-
"""
Cliente HTTP del endpoint RecuérdaMe ``POST /v1/integrations/atenea/activity``.

Devuelve el paquete users + login_logs + sessionGame para enriquecer cruces
clínicos en Atenea. Si falta configuración o la API falla, eleva
``RecuerdameActivityError`` con mensaje seguro para el dashboard.

El endpoint acepta como máximo ``MAX_IDENTIFICADORES`` (emails + documentos) por
llamada, por lo que ``consultar_actividad`` divide en lotes y une las respuestas.
También consulta ``POST /v1/integrations/atenea/forms`` (form_answers y
event_enrolls por id Mongo) con ``consultar_formularios``.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

TIMEOUT = (5, 45)
CACHE_SEGUNDOS = 15 * 60
RUTA_ACTIVITY = "/v1/integrations/atenea/activity"
RUTA_FORMS = "/v1/integrations/atenea/forms"
# Límite del servidor (emails + documentos por llamada y user_ids por llamada).
MAX_IDENTIFICADORES = 100
MENSAJE_ERROR = (
    "No fue posible consultar la actividad autenticada de RecuérdaMe. "
    "Revise la clave de integración o intente más tarde."
)
MENSAJE_ERROR_FORMS = (
    "No fue posible consultar los formularios de RecuérdaMe (el endpoint puede "
    "no estar desplegado todavía o la clave de integración no es válida)."
)


class RecuerdameActivityError(Exception):
    """Fallo al llamar al endpoint de actividad; ``str`` es seguro para UI."""


def _base_url():
    return (getattr(settings, "RECUERDAME_API_URL", "") or "").rstrip("/")


def _api_key():
    return (getattr(settings, "RECUERDAME_ATENEA_API_KEY", "") or "").strip()


def configurado():
    return bool(_base_url() and _api_key())


def consultar_actividad(emails, documents, date_from, date_to, include=None):
    """
    POST batch al endpoint de actividad (en lotes de ``MAX_IDENTIFICADORES``).

    ``date_from`` / ``date_to``: ``date``, datetime o ``YYYY-MM-DD``.
    Retorna el dict JSON unido (``users``, ``not_found``, ``users_count``).
    """
    if not configurado():
        raise RecuerdameActivityError(
            "Falta configurar RECUERDAME_API_URL o RECUERDAME_ATENEA_API_KEY."
        )

    emails = sorted({str(e).strip().lower() for e in (emails or []) if str(e).strip()})
    documents = sorted({str(d).strip() for d in (documents or []) if str(d).strip()})
    if not emails and not documents:
        return {
            "users": [],
            "not_found": {"emails": [], "documents": []},
            "users_count": 0,
        }

    from_s = _fecha_iso(date_from)
    to_s = _fecha_iso(date_to)
    include = include or ["logins", "sessions"]

    identificadores = [("emails", e) for e in emails] + [
        ("documents", d) for d in documents
    ]
    usuarios = {}
    no_encontrados = {"emails": [], "documents": []}
    for lote in _lotes(identificadores, MAX_IDENTIFICADORES):
        lote_emails = [v for tipo, v in lote if tipo == "emails"]
        lote_docs = [v for tipo, v in lote if tipo == "documents"]
        datos = _consultar_lote_actividad(
            lote_emails, lote_docs, from_s, to_s, include
        )
        for usuario in datos.get("users") or []:
            if not isinstance(usuario, dict):
                continue
            clave = usuario.get("mongo_id") or f"{usuario.get('email')}|{usuario.get('document')}"
            usuarios.setdefault(clave, usuario)
        faltantes = datos.get("not_found") or {}
        no_encontrados["emails"].extend(faltantes.get("emails") or [])
        no_encontrados["documents"].extend(faltantes.get("documents") or [])

    lista = list(usuarios.values())
    return {
        "from": from_s,
        "to": to_s,
        "users": lista,
        "not_found": no_encontrados,
        "users_count": len(lista),
    }


def consultar_formularios(user_ids, date_from, date_to):
    """
    POST batch a ``/v1/integrations/atenea/forms`` por ids Mongo (``mongo_id``).

    Devuelve ``{"users": [...], "users_count": n}`` con ``form_answers`` y
    ``event_enrolls`` por usuario (metadatos y conteos, sin contenido).
    """
    if not configurado():
        raise RecuerdameActivityError(
            "Falta configurar RECUERDAME_API_URL o RECUERDAME_ATENEA_API_KEY."
        )
    ids = sorted({str(i).strip() for i in (user_ids or []) if str(i).strip()})
    if not ids:
        return {"users": [], "users_count": 0}

    from_s = _fecha_iso(date_from)
    to_s = _fecha_iso(date_to)
    usuarios = []
    for lote in _lotes(ids, MAX_IDENTIFICADORES):
        clave = _clave_cache("recuerdame_forms", from_s, to_s, ",".join(lote))
        datos = cache.get(clave)
        if datos is None:
            datos = _post(
                RUTA_FORMS,
                {"user_ids": lote, "from": from_s, "to": to_s},
                MENSAJE_ERROR_FORMS,
            )
            cache.set(clave, datos, CACHE_SEGUNDOS)
        usuarios.extend(u for u in datos.get("users") or [] if isinstance(u, dict))
    return {"users": usuarios, "users_count": len(usuarios)}


def indice_formularios_por_user_id(datos):
    """``user_id`` (id Mongo) → fila de formularios."""
    return {
        str(u.get("user_id")): u
        for u in (datos or {}).get("users") or []
        if isinstance(u, dict) and u.get("user_id")
    }


def _clave_cache(prefijo, *partes):
    """Clave corta (hash): los lotes de identificadores superan los 250 caracteres de memcached."""
    huella = hashlib.sha1("|".join(partes).encode("utf-8")).hexdigest()
    return f"{prefijo}:{huella}"


def _lotes(elementos, tamano):
    for inicio in range(0, len(elementos), tamano):
        yield elementos[inicio : inicio + tamano]


def _consultar_lote_actividad(emails, documents, from_s, to_s, include):
    clave = _clave_cache(
        "recuerdame_act",
        from_s,
        to_s,
        ",".join(emails),
        ",".join(documents),
        ",".join(include),
    )
    en_cache = cache.get(clave)
    if en_cache is not None:
        return en_cache
    datos = _post(
        RUTA_ACTIVITY,
        {
            "emails": emails,
            "documents": documents,
            "from": from_s,
            "to": to_s,
            "include": include,
        },
    )
    cache.set(clave, datos, CACHE_SEGUNDOS)
    return datos


def _post(ruta, cuerpo, mensaje_error=MENSAJE_ERROR):
    """POST JSON con la clave de integración; devuelve un dict o eleva ``RecuerdameActivityError``."""
    url = f"{_base_url()}{ruta}"
    headers = {
        "Content-Type": "application/json",
        "X-Atenea-Api-Key": _api_key(),
    }
    try:
        respuesta = requests.post(url, headers=headers, json=cuerpo, timeout=TIMEOUT)
        respuesta.raise_for_status()
        datos = respuesta.json()
    except requests.exceptions.RequestException as exc:
        estado = getattr(getattr(exc, "response", None), "status_code", None)
        logger.error(
            "Error al consultar RecuérdaMe %s (HTTP %s): %s", ruta, estado, exc
        )
        raise RecuerdameActivityError(mensaje_error) from None
    except ValueError:
        logger.error("Respuesta no JSON de RecuérdaMe %s.", ruta)
        raise RecuerdameActivityError(mensaje_error) from None

    if not isinstance(datos, dict):
        raise RecuerdameActivityError(mensaje_error)
    return datos


def indice_por_email_y_documento(datos):
    """Índices ``email`` / ``document`` → fila de usuario del paquete."""
    por_email = {}
    por_documento = {}
    for user in (datos or {}).get("users") or []:
        if not isinstance(user, dict):
            continue
        email = str(user.get("email") or "").strip().lower()
        doc = str(user.get("document") or "").strip()
        if email and email not in por_email:
            por_email[email] = user
        if doc and doc not in por_documento:
            por_documento[doc] = user
    return por_email, por_documento


def _fecha_iso(valor):
    if isinstance(valor, date):
        return valor.isoformat()
    texto = str(valor or "").strip()
    return texto[:10] if texto else ""
