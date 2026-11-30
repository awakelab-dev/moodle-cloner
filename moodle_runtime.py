"""Versiones de PHP y Moodle por plataforma.

Durante la migracion a Moodle 4.5 / PHP 8.3 conviven en un mismo host
plataformas en PHP 8.1 y en PHP 8.3 (Sanase fue la primera en migrar). El
binario `php` a secas es el que diga `update-alternatives` en ese host, que no
tiene por que coincidir con la plataforma: un `upgrade.php` de una plataforma
4.2 corrido con PHP 8.3, o un backup de una 4.5 corrido con 8.1, falla o deja
la plataforma a medio migrar.

Por eso cada entrada del inventario puede declarar `php_version` ("8.3") y
`moodle_version` ("4.5"), y todo comando PHP contra Moodle pasa por
``php_cli()``, que devuelve `php8.3` (el binario versionado que instalan los
paquetes de Ubuntu/ondrej) o `php` si la plataforma no lo declara, que es el
comportamiento de siempre.

Solo stdlib: lo importan app.py, course_copier, plugin_routes, alexia_routes y
platform_check.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

DEFAULT_PHP_CLI = "php"

_PHP_RE = re.compile(r"^(?:php)?\s*(\d+)\.(\d+)(?:\.\d+)?$", re.IGNORECASE)
_MOODLE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?\+?$")

# Rango de PHP soportado por cada rama de Moodle (notas de version oficiales).
# Solo se usa para avisar en la verificacion; nunca bloquea un comando.
PHP_SUPPORT: dict[str, tuple[str, str]] = {
    "4.1": ("7.4", "8.1"),
    "4.2": ("8.0", "8.2"),
    "4.3": ("8.0", "8.2"),
    "4.4": ("8.1", "8.3"),
    "4.5": ("8.1", "8.3"),
    "5.0": ("8.2", "8.4"),
    "5.1": ("8.2", "8.4"),
}


def normalize_php_version(value: Any) -> str:
    """'8.3', 'php8.3', '8.3.6' -> '8.3'. Vacio -> ''. Otra cosa -> ValueError."""
    text = str(value or "").strip()
    if not text:
        return ""
    match = _PHP_RE.match(text)
    if not match:
        raise ValueError(
            f"Version de PHP invalida: '{text}'. Usa mayor.menor, por ejemplo 8.3."
        )
    return f"{int(match.group(1))}.{int(match.group(2))}"


def normalize_moodle_version(value: Any) -> str:
    """'4.5', '4.5.2', '4.5.2+' -> se conserva sin el '+'. Vacio -> ''."""
    text = str(value or "").strip()
    if not text:
        return ""
    match = _MOODLE_RE.match(text)
    if not match:
        raise ValueError(
            f"Version de Moodle invalida: '{text}'. Usa mayor.menor, por ejemplo 4.5."
        )
    parts = [str(int(match.group(1))), str(int(match.group(2)))]
    if match.group(3) is not None:
        parts.append(str(int(match.group(3))))
    return ".".join(parts)


def moodle_branch(version: Any) -> str:
    """'4.5.2' -> '4.5'. Vacio o invalido -> ''."""
    try:
        normalized = normalize_moodle_version(version)
    except ValueError:
        return ""
    return ".".join(normalized.split(".")[:2]) if normalized else ""


def php_cli_for_version(php_version: Any) -> str:
    try:
        version = normalize_php_version(php_version)
    except ValueError:
        version = ""
    return f"php{version}" if version else DEFAULT_PHP_CLI


def php_cli(server: Optional[Mapping[str, Any]]) -> str:
    """Binario PHP para los comandos CLI de Moodle de esta plataforma."""
    if not server:
        return DEFAULT_PHP_CLI
    return php_cli_for_version(server.get("php_version"))


def _as_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def php_compat_problem(moodle_version: Any, php_version: Any) -> str:
    """Texto del problema si la combinacion no esta soportada; '' si esta bien
    o si no hay datos suficientes para decidir."""
    branch = moodle_branch(moodle_version)
    try:
        php = normalize_php_version(php_version)
    except ValueError:
        return ""
    if not branch or not php or branch not in PHP_SUPPORT:
        return ""
    low, high = PHP_SUPPORT[branch]
    if not (_as_tuple(low) <= _as_tuple(php) <= _as_tuple(high)):
        return (
            f"Moodle {branch} soporta PHP {low} a {high}; la plataforma declara PHP {php}."
        )
    return ""


def parse_moodle_release(version_php: str) -> str:
    """Extrae '4.5.2' de la linea `$release = '4.5.2+ (Build: ...)';` de version.php."""
    match = re.search(r"\$release\s*=\s*['\"](\d+\.\d+(?:\.\d+)?)", version_php or "")
    return match.group(1) if match else ""
