"""HTTP-shaped wrappers around course_copier.

Pure functions that take parsed Python inputs and return plain dicts, or raise
``CourseRouteError`` / ``ValueError`` on error. The HTTP handler in app.py is
responsible for turning these into responses.
"""
from __future__ import annotations

import json
import re
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

import db
import moodle_runtime
import platform_check
from course_copier import (
    INVENTORY_FILE,
    copy_course_between_servers,
    create_course_category,
    get_course_categories,
    load_inventory,
)


ROOT = Path(__file__).resolve().parent
INVENTORY_PATH = ROOT / INVENTORY_FILE


class CourseRouteError(Exception):
    """Raised when an operation fails in a way that has a specific HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# --- Inventory IO -------------------------------------------------------

def _load_servers() -> list[dict[str, Any]]:
    try:
        return load_inventory(INVENTORY_PATH)
    except FileNotFoundError as exc:
        raise CourseRouteError(500, str(exc)) from exc
    except Exception as exc:
        raise CourseRouteError(400, str(exc)) from exc


def _write_inventory(servers: list[dict[str, Any]]) -> None:
    INVENTORY_PATH.write_text(
        json.dumps(servers, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _select_server(servers: list[dict[str, Any]], index: int) -> dict[str, Any]:
    if index < 0 or index >= len(servers):
        raise CourseRouteError(404, f"La plataforma #{index} no existe.")
    return servers[index]


# --- Server (de)serialization ------------------------------------------

def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "si", "sí", "on"}


def _server_capabilities(server: dict[str, Any]) -> dict[str, Any]:
    """Qué módulos puede usar esta plataforma, y qué le falta si no puede.

    Se deriva de los campos del inventario en vez de guardarse como flags
    aparte: una entrada a la que le falta 'vhost_path' *no puede* servir de
    origen al clonador de instancias, y guardar un booleano suelto que diga lo
    contrario solo mueve el error a la mitad del job.

    Instalación de plugins y clonación de cursos comparten requisitos porque
    ambos hablan por paramiko contra 'moodle_path' con 'web_user' (paramiko
    acepta llave *o* contraseña). El clonador de instancias es más exigente:
    autentica con ``ssh -o BatchMode=yes -i <clave>``, así que 'ssh_password'
    no le sirve, y además necesita 'moodledata_path' y 'vhost_path' para
    copiar los archivos y el vhost de Nginx.
    """
    def missing_of(fields: tuple[str, ...]) -> list[str]:
        return [f for f in fields if not str(server.get(f) or "").strip()]

    ssh_any = missing_of(("host", "ssh_user"))
    if not (server.get("ssh_key_path") or server.get("ssh_password")):
        ssh_any.append("ssh_key_path o ssh_password")

    moodle_ssh = ssh_any + missing_of(("moodle_path", "web_user"))
    platform = (
        missing_of(("host", "ssh_user", "ssh_key_path"))
        + missing_of(("moodle_path", "moodledata_path", "vhost_path"))
    )

    def cap(missing: list[str]) -> dict[str, Any]:
        return {"ok": not missing, "missing": missing}

    return {
        "plugin_install": cap(list(moodle_ssh)),
        "course_clone": cap(list(moodle_ssh)),
        "platform_clone": cap(platform),
    }


def _public_server(server: dict[str, Any], index: int) -> dict[str, Any]:
    if server.get("ssh_key_path"):
        auth_method = "Llave SSH"
    elif server.get("ssh_password"):
        auth_method = "Contraseña SSH"
    else:
        auth_method = "Agente SSH / credenciales del sistema"
    return {
        "index": index,
        "name": server["name"],
        "url": str(server.get("url") or "").strip(),
        "host": server["host"],
        "port": int(server.get("port", 22)),
        "ssh_user": server["ssh_user"],
        "moodle_path": server["moodle_path"],
        "moodledata_path": server.get("moodledata_path") or "",
        "vhost_path": server.get("vhost_path") or "",
        "web_user": server["web_user"],
        "web_group": server.get("web_group") or server["web_user"],
        "sudo_requires_password": bool(server.get("sudo_requires_password", False)),
        # Versiones declaradas en Plataformas. Vacias = no declaradas: los
        # comandos usan `php` del sistema, como antes (ver moodle_runtime).
        "moodle_version": str(server.get("moodle_version") or ""),
        "php_version": str(server.get("php_version") or ""),
        "php_cli": moodle_runtime.php_cli(server),
        "auth_method": auth_method,
        "has_ssh_key": bool(server.get("ssh_key_path")),
        "capabilities": _server_capabilities(server),
    }


def _admin_server(server: dict[str, Any], index: int) -> dict[str, Any]:
    public = _public_server(server, index)
    public.update(
        {
            "ssh_key_path": server.get("ssh_key_path") or "",
            "has_ssh_password": bool(server.get("ssh_password")),
            "has_ssh_key_passphrase": bool(server.get("ssh_key_passphrase")),
            "has_sudo_password": bool(server.get("sudo_password")),
        }
    )
    return public


def _secret_value(
    payload: dict[str, Any],
    existing: Optional[dict[str, Any]],
    field_name: str,
) -> str:
    raw_value = payload.get(field_name)
    value = str(raw_value).strip() if raw_value is not None else ""
    if value:
        return value
    if existing is not None:
        return str(existing.get(field_name) or "")
    return ""


def _server_from_payload(
    payload: dict[str, Any],
    *,
    existing: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise CourseRouteError(400, "La plataforma debe enviarse como un objeto JSON.")

    def read_text(field_name: str, *, required: bool = False, default: str = "") -> str:
        raw_value = payload.get(field_name, default)
        value = str(raw_value).strip() if raw_value is not None else ""
        if required and not value:
            raise CourseRouteError(400, f"El campo '{field_name}' es obligatorio.")
        return value

    name = read_text("name", required=True)
    url = read_text("url").rstrip("/")
    if url and not re.fullmatch(r"https?://[^\s/]+(/[^\s]*)?", url):
        raise CourseRouteError(
            400,
            "La URL de la plataforma debe empezar con http:// o https:// "
            "(por ejemplo https://ejemplo.awakelab.world).",
        )
    host = read_text("host", required=True)
    ssh_user = read_text("ssh_user", required=True)
    moodle_path = read_text("moodle_path", required=True).rstrip("/")
    moodledata_path = read_text("moodledata_path").rstrip("/")
    vhost_path = read_text("vhost_path")
    web_user = read_text("web_user", required=True)
    web_group = read_text("web_group") or web_user
    ssh_key_path = read_text("ssh_key_path")
    try:
        moodle_version = moodle_runtime.normalize_moodle_version(read_text("moodle_version"))
        php_version = moodle_runtime.normalize_php_version(read_text("php_version"))
    except ValueError as exc:
        raise CourseRouteError(400, str(exc)) from exc

    try:
        port = int(payload.get("port", 22))
    except (TypeError, ValueError) as exc:
        raise CourseRouteError(400, "El puerto SSH debe ser un número válido.") from exc
    if port <= 0 or port > 65535:
        raise CourseRouteError(400, "El puerto SSH debe estar entre 1 y 65535.")

    server = {
        "name": name,
        "url": url,
        "host": host,
        "port": port,
        "ssh_user": ssh_user,
        "ssh_password": _secret_value(payload, existing, "ssh_password"),
        "ssh_key_path": ssh_key_path,
        "ssh_key_passphrase": _secret_value(payload, existing, "ssh_key_passphrase"),
        "moodle_path": moodle_path,
        "moodledata_path": moodledata_path,
        "vhost_path": vhost_path,
        "moodle_version": moodle_version,
        "php_version": php_version,
        "web_user": web_user,
        "web_group": web_group,
        "sudo_requires_password": _as_bool(payload.get("sudo_requires_password", False)),
        "sudo_password": _secret_value(payload, existing, "sudo_password"),
    }

    if not server["ssh_password"] and not server["ssh_key_path"]:
        raise CourseRouteError(400, "Debes indicar contraseña SSH o ruta de llave SSH.")
    if server["sudo_requires_password"] and not server["sudo_password"]:
        raise CourseRouteError(400, "Indica la contraseña sudo o desactiva 'sudo requiere contraseña'.")
    return server


# --- ServerResult serialization ----------------------------------------

def _serialize_result(result: Any) -> dict[str, Any]:
    return {
        "server_name": result.server_name,
        "success": result.success,
        "error_detail": result.error_detail,
        "data": result.data,
        "command_logs": [
            {
                "step": log.step,
                "command": log.command,
                "exit_status": log.exit_status,
                "stdout": log.stdout,
                "stderr": log.stderr,
            }
            for log in result.command_logs
        ],
    }


# --- Public endpoints (called from MoodleCloneHandler) ------------------

def list_servers() -> dict[str, Any]:
    servers = _load_servers()
    return {
        "inventory_file": INVENTORY_PATH.name,
        "count": len(servers),
        "servers": [_public_server(s, i) for i, s in enumerate(servers)],
    }


def list_categories(server_index: int) -> dict[str, Any]:
    servers = _load_servers()
    server = _select_server(servers, server_index)
    result = get_course_categories(server)
    if not result.success:
        raise CourseRouteError(
            502,
            result.error_detail or "No fue posible obtener las categorías del Moodle destino.",
        )
    categories = result.data.get("categories") or []
    return {
        "server": _public_server(server, server_index),
        "count": len(categories),
        "categories": categories,
    }


def create_category(server_index: int, payload: dict[str, Any]) -> dict[str, Any]:
    servers = _load_servers()
    server = _select_server(servers, server_index)
    name = str(payload.get("name") or "").strip()
    if not name:
        raise CourseRouteError(400, "El nombre de la nueva categoría es obligatorio.")
    try:
        parent = int(payload.get("parent") or 0)
    except (TypeError, ValueError) as exc:
        raise CourseRouteError(400, "La categoría padre debe ser un ID numérico.") from exc
    if parent < 0:
        raise CourseRouteError(400, "La categoría padre no puede ser negativa.")

    result = create_course_category(server, name, parent)
    if not result.success:
        raise CourseRouteError(
            502,
            result.error_detail or "No fue posible crear la categoría en Moodle destino.",
        )
    category = result.data.get("category")
    if not category:
        raise CourseRouteError(502, "Moodle no devolvió la categoría creada.")
    return {
        "message": "Categoría creada correctamente.",
        "server": _public_server(server, server_index),
        "category": category,
    }


def admin_list_servers() -> dict[str, Any]:
    servers = _load_servers()
    return {
        "inventory_file": INVENTORY_PATH.name,
        "count": len(servers),
        "servers": [_admin_server(s, i) for i, s in enumerate(servers)],
    }


def admin_create_server(payload: dict[str, Any]) -> dict[str, Any]:
    servers = _load_servers()
    servers.append(_server_from_payload(payload))
    _write_inventory(servers)
    saved = _load_servers()
    new_index = len(saved) - 1
    return {
        "message": "Plataforma agregada correctamente.",
        "server": _admin_server(saved[new_index], new_index),
    }


def admin_update_server(server_index: int, payload: dict[str, Any]) -> dict[str, Any]:
    servers = _load_servers()
    existing = _select_server(servers, server_index)
    servers[server_index] = _server_from_payload(payload, existing=existing)
    _write_inventory(servers)
    saved = _load_servers()
    return {
        "message": "Plataforma actualizada correctamente.",
        "server": _admin_server(saved[server_index], server_index),
    }


def admin_verify_server(server_index: int) -> dict[str, Any]:
    """Verifica una sola plataforma. La UI llama a este endpoint una vez por
    plataforma y resuelve varias en paralelo, en vez de un unico request que
    verifique las 35: asi cada resultado aparece en cuanto esta listo y ningun
    request queda colgado detras del servidor mas lento."""
    servers = _load_servers()
    server = _select_server(servers, server_index)
    return platform_check.verify_server(server, server_index)


def admin_delete_server(server_index: int) -> dict[str, Any]:
    servers = _load_servers()
    if len(servers) <= 1:
        raise CourseRouteError(400, "Debe quedar al menos una plataforma registrada.")
    removed = _select_server(servers, server_index)
    servers.pop(server_index)
    _write_inventory(servers)
    saved = _load_servers()
    return {
        "message": f"Plataforma '{removed['name']}' eliminada correctamente.",
        "count": len(saved),
        "servers": [_admin_server(s, i) for i, s in enumerate(saved)],
    }


# --- Course copy (JSON body instead of multipart) ----------------------

def _coerce_indexes(value: Any) -> list[int]:
    if not isinstance(value, list) or not value:
        raise CourseRouteError(400, "Debes seleccionar al menos una plataforma destino.")
    out: list[int] = []
    for item in value:
        if not isinstance(item, int) or isinstance(item, bool):
            raise CourseRouteError(400, "La selección de plataformas contiene valores inválidos.")
        out.append(item)
    return out


def _coerce_category_path(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise CourseRouteError(400, "La ruta de categoría destino debe enviarse como un array JSON.")
    if len(value) > 50:
        raise CourseRouteError(400, "La ruta de categoría destino es demasiado profunda.")
    out: list[str] = []
    for item in value:
        name = str(item or "").strip()
        if not name:
            raise CourseRouteError(400, "La ruta de categoría destino contiene nombres vacíos.")
        if len(name) > 255:
            raise CourseRouteError(400, "La ruta de categoría destino contiene un nombre demasiado largo.")
        out.append(name)
    return out


def _coerce_category_paths(value: Any, selected: list[int]) -> dict[int, list[str]]:
    if not isinstance(value, dict):
        raise CourseRouteError(400, "Las rutas por plataforma deben enviarse como objeto JSON.")
    selected_set = set(selected)
    out: dict[int, list[str]] = {}
    for raw_key, raw_path in value.items():
        try:
            idx = int(str(raw_key))
        except (TypeError, ValueError) as exc:
            raise CourseRouteError(400, "Las rutas por plataforma contienen claves inválidas.") from exc
        if idx not in selected_set:
            raise CourseRouteError(400, f"La plataforma #{idx} no está seleccionada como destino.")
        out[idx] = _coerce_category_path(raw_path)
    return out


def _coerce_category_ids(
    value: Any,
    selected: list[int],
    required: list[int],
) -> dict[int, int]:
    if not isinstance(value, dict):
        raise CourseRouteError(400, "La selección de categorías destino debe enviarse como objeto JSON.")
    selected_set = set(selected)
    required_set = set(required)
    if not required_set.issubset(selected_set):
        raise CourseRouteError(400, "La selección requerida de categorías destino no coincide con los destinos seleccionados.")
    out: dict[int, int] = {}
    for raw_key, raw_id in value.items():
        try:
            idx = int(str(raw_key))
        except (TypeError, ValueError) as exc:
            raise CourseRouteError(400, "La selección de categorías destino contiene claves inválidas.") from exc
        if idx not in selected_set:
            raise CourseRouteError(400, f"La plataforma #{idx} no está seleccionada como destino.")
        if raw_id in (None, ""):
            if idx in required_set:
                raise CourseRouteError(400, f"Selecciona una categoría destino válida para la plataforma #{idx}.")
            continue
        try:
            cat_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise CourseRouteError(400, f"Selecciona una categoría destino válida para la plataforma #{idx}.") from exc
        if cat_id <= 0:
            raise CourseRouteError(400, f"Selecciona una categoría destino válida para la plataforma #{idx}.")
        out[idx] = cat_id
    missing = [i for i in required_set if i not in out]
    if missing:
        joined = ", ".join(f"#{i}" for i in sorted(missing))
        raise CourseRouteError(400, f"Selecciona una categoría destino válida para la(s) plataforma(s): {joined}.")
    return out


def plan_copy(payload: dict[str, Any]) -> dict[str, Any]:
    """Valida el payload y resuelve origen y destinos. No ejecuta nada.

    Se separo de la ejecucion para que el request pueda validar y responder
    enseguida, y la copia corra en un hilo aparte.

    Expected JSON body:
        source_index: int
        course_id: int (>1)
        destination_indexes: list[int]
        destination_categories: dict[str|int, int]    # optional
        destination_category_path: list[str]           # optional, global path for all dests
        destination_category_paths: dict[str|int, list[str]]  # optional, per-dest path
        destination_use_source_path: bool              # default True
    """
    if not isinstance(payload, dict):
        raise CourseRouteError(400, "El cuerpo de la solicitud debe ser un objeto JSON.")

    try:
        source_index = int(payload.get("source_index"))
    except (TypeError, ValueError) as exc:
        raise CourseRouteError(400, "source_index inválido.") from exc
    try:
        course_id = int(payload.get("course_id"))
    except (TypeError, ValueError) as exc:
        raise CourseRouteError(400, "course_id inválido.") from exc
    if course_id <= 1:
        raise CourseRouteError(400, "Ingresa un ID de curso válido mayor a 1.")

    selected = _coerce_indexes(payload.get("destination_indexes"))
    if source_index in selected:
        raise CourseRouteError(400, "La plataforma origen no debe estar seleccionada como destino.")

    raw_global_path = payload.get("destination_category_path", [])
    global_path = _coerce_category_path(raw_global_path) if raw_global_path else []
    raw_per_dest_paths = payload.get("destination_category_paths", {})
    per_dest_paths = _coerce_category_paths(raw_per_dest_paths, selected) if raw_per_dest_paths else {}

    use_source_path = bool(payload.get("destination_use_source_path", True))
    if global_path or per_dest_paths:
        use_source_path = False
    if global_path and per_dest_paths:
        raise CourseRouteError(
            400,
            "No combines una ruta global y rutas por plataforma al mismo tiempo. Usa solo una modalidad de ruta destino.",
        )

    if use_source_path:
        category_ids: dict[int, int] = {}
        per_dest_paths = {}
    else:
        if global_path:
            per_dest_paths = {idx: list(global_path) for idx in selected}
        required = [idx for idx in selected if idx not in per_dest_paths]
        raw_cats = payload.get("destination_categories", {})
        category_ids = _coerce_category_ids(raw_cats, selected, required) if raw_cats else _coerce_category_ids({}, selected, required)
        overlap = sorted(set(category_ids).intersection(per_dest_paths))
        if overlap:
            joined = ", ".join(f"#{i}" for i in overlap)
            raise CourseRouteError(
                400,
                f"No se puede definir categoría por ID y ruta al mismo tiempo para la(s) plataforma(s): {joined}.",
            )
        unresolved = [idx for idx in selected if idx not in category_ids and idx not in per_dest_paths]
        if unresolved:
            joined = ", ".join(f"#{i}" for i in unresolved)
            raise CourseRouteError(
                400,
                f"Falta definir categoría o ruta destino para la(s) plataforma(s): {joined}.",
            )

    servers = _load_servers()
    source_server = _select_server(servers, source_index)
    destination_servers: list[dict[str, Any]] = []
    for idx in selected:
        d = dict(_select_server(servers, idx))
        if idx in per_dest_paths:
            d["destination_category_path"] = list(per_dest_paths[idx])
        elif idx in category_ids:
            d["destination_category_id"] = category_ids[idx]
        destination_servers.append(d)

    return {
        "course_id": course_id,
        "source_server": source_server,
        "destination_servers": destination_servers,
    }


# --- Copia de curso como job en background ------------------------------
# Antes esto corria dentro del request: la copia hace backup + SFTP + restore
# por destino, tarda minutos, y el navegador tenia que quedarse esperando con
# un "no cierres esta pagina". Mas alla de la incomodidad, cualquier proxy con
# un read timeout por debajo de la duracion real corta la respuesta mientras el
# trabajo sigue, y el usuario nunca se enteraba de como termino.

_copy_jobs: dict[str, dict[str, Any]] = {}
_copy_jobs_lock = threading.Lock()


_AWK_NOTES = {
    "migrado": "informes creados",
    "ya_tiene_informes": "ya tenia informes de Awakelab",
    "con_alumnos": "tiene alumnos: se migra en el barrido",
    "error_replica": "ERROR en la migracion de informes (revisar)",
    "error_verificacion": "ERROR en la verificacion de informes (revisar)",
    "error": "no se pudo migrar los informes (revisar)",
}


def _awk_note(awk: Any) -> str:
    """Texto corto para el mensaje del destino; vacio cuando no aplica (sin iTOP, sin script, sin migrar)."""
    if not isinstance(awk, dict):
        return ""
    estado = str(awk.get("estado") or "")
    nota = _AWK_NOTES.get(estado)
    if not nota:
        return ""
    if estado == "migrado" and awk.get("informes_creados"):
        nota = f"{awk['informes_creados']} {nota}"
    return f" · Awakelab: {nota}"


def _copy_job_event(job_id: str, total: int):
    """Traductor de eventos de course_copier a filas en la base."""
    def handler(name: str, data: dict[str, Any]) -> None:
        try:
            if name == "backup_start":
                db.course_copy_set_status(
                    job_id, "running", stage="backup",
                    message=f"Generando backup del curso {data.get('course_id')} en {data.get('source')}",
                )
            elif name == "backup_done":
                if data.get("success"):
                    db.course_copy_set_status(
                        job_id, "running", stage="restore",
                        message=f"Backup listo. Restaurando en {total} destino(s).",
                    )
            elif name == "target_start":
                db.course_copy_update_target(
                    job_id, data["index"], "running", message="Restaurando...",
                )
            elif name == "target_done":
                result = data["result"]
                payload = None
                if result.success:
                    payload = {
                        "awk_informes": result.data.get("awk_informes"),
                        "course_id": result.data.get("course_id"),
                        "course_url": result.data.get("course_url"),
                        "category_id": result.data.get("category_id"),
                        "category_name": result.data.get("category_name"),
                    }
                db.course_copy_update_target(
                    job_id, data["index"],
                    "completed" if result.success else "error",
                    message=("Restaurado" + _awk_note(result.data.get("awk_informes"))) if result.success else None,
                    result=payload,
                    error=(result.error_detail or None) if not result.success else None,
                )
        except Exception as exc:  # noqa: BLE001 - reportar no debe matar la copia
            print(f"[cc] no se pudo persistir el evento {name} de {job_id}: {exc}", flush=True)
    return handler


def _run_copy_job(job_id: str, plan: dict[str, Any]) -> None:
    course_id = plan["course_id"]
    source_server = plan["source_server"]
    destination_servers = plan["destination_servers"]
    on_event = _copy_job_event(job_id, len(destination_servers))
    try:
        with tempfile.TemporaryDirectory(prefix="moodle_course_transfer_") as tmp_dir:
            source_result, results = copy_course_between_servers(
                source_server=source_server,
                destination_servers=destination_servers,
                course_id=course_id,
                local_work_dir=Path(tmp_dir),
                on_event=on_event,
            )
        with _copy_jobs_lock:
            entry = _copy_jobs.get(job_id)
            if entry is not None:
                entry["source"] = _serialize_result(source_result)
                entry["results"] = [_serialize_result(r) for r in results]
        if not source_result.success:
            db.course_copy_set_status(
                job_id, "failed", stage="backup",
                message="El backup del curso origen fallo; no se toco ningun destino.",
                error=source_result.error_detail or "El backup fallo.",
                finished=True,
            )
            return
        ok = sum(1 for r in results if r.success)
        db.course_copy_set_status(
            job_id, "completed", stage="done",
            message=f"{ok} de {len(results)} destino(s) restaurados.",
            finished=True,
        )
    except Exception as exc:  # noqa: BLE001
        db.course_copy_set_status(
            job_id, "failed", stage="error", error=str(exc), finished=True,
        )


def start_copy(payload: dict[str, Any], started_by: Optional[str] = None) -> dict[str, Any]:
    """Valida, registra el job y devuelve enseguida. La copia sigue en un hilo."""
    active = db.course_copy_latest(active_only=True)
    if active:
        raise CourseRouteError(
            409,
            f"Ya hay una copia en curso ({active['done_count']}/{active['total']} destinos, "
            f"curso {active['course_id']}). Espera a que termine antes de lanzar otra.",
        )

    plan = plan_copy(payload)
    destinations = plan["destination_servers"]
    job_id = uuid.uuid4().hex[:12]
    db.course_copy_create(
        job_id,
        course_id=plan["course_id"],
        source_name=str(plan["source_server"].get("name") or ""),
        targets=[
            {
                "server_index": None,
                "server_name": str(d.get("name") or ""),
                "server_host": str(d.get("host") or ""),
            }
            for d in destinations
        ],
        started_by=started_by,
    )
    with _copy_jobs_lock:
        _copy_jobs[job_id] = {"id": job_id, "source": None, "results": None}
    threading.Thread(target=_run_copy_job, args=(job_id, plan), daemon=True).start()
    return {
        "job_id": job_id,
        "course_id": plan["course_id"],
        "total": len(destinations),
        "status": "pending",
    }


def get_copy_job(job_id: str) -> Optional[dict[str, Any]]:
    progress = db.course_copy_progress(job_id)
    if progress is None:
        return None
    with _copy_jobs_lock:
        entry = _copy_jobs.get(job_id)
    progress["live"] = entry is not None
    # Los logs por comando solo existen en memoria y son enormes: se entregan
    # aparte, no en la consulta de progreso.
    progress["has_detail"] = bool(entry and entry.get("results"))
    return progress


def get_latest_copy_job() -> Optional[dict[str, Any]]:
    progress = db.course_copy_latest()
    return get_copy_job(progress["id"]) if progress else None


def get_copy_targets(job_id: str) -> dict[str, Any]:
    if db.course_copy_progress(job_id) is None:
        raise CourseRouteError(404, "Copia no encontrada.")
    return {"job_id": job_id, "targets": db.course_copy_targets(job_id)}


def get_copy_logs(job_id: str) -> dict[str, Any]:
    """Resultado completo con los logs de comandos, si el job sigue en memoria."""
    with _copy_jobs_lock:
        entry = _copy_jobs.get(job_id)
    if not entry or not entry.get("results"):
        raise CourseRouteError(
            404,
            "No hay logs en memoria para esta copia (el proceso se reinicio, o "
            "la copia todavia no termino). El resumen por destino sigue disponible.",
        )
    return {"job_id": job_id, "source": entry["source"], "results": entry["results"]}


def mark_interrupted_copy_jobs() -> list[str]:
    """Cierra las copias que quedaron a medias por un reinicio del proceso.

    A diferencia de los lotes de Alexia, aca NO se reanuda: el .mbz del backup
    vive en un TemporaryDirectory local que desaparece con el proceso, asi que
    no hay nada desde donde continuar. Se marcan y hay que relanzarlas.
    """
    try:
        stale = db.course_copy_unfinished()
    except Exception as exc:  # noqa: BLE001
        print(f"[cc] no se pudieron revisar copias a medias: {exc}", flush=True)
        return []
    for job_id in stale:
        db.course_copy_set_status(
            job_id, "interrupted",
            error="El proceso del servidor se reinicio durante la copia. "
                  "El backup temporal se perdio: hay que relanzarla.",
            finished=True,
        )
    return stale
