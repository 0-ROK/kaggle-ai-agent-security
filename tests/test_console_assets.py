"""Every module a served console imports must itself be a served route.

The frontend suite resolves imports through Node's filesystem loader, so a
shared module that no server exposes still passes there and only fails in the
browser as a 404.  This walks the served import graph the way a browser does.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest

from lab.observer import server as observer_server
from lab.operator import server as operator_server

_IMPORT_SPECIFIER = re.compile(
    r"""(?:^|\n)\s*(?:import|export)\b[^;'"]*?from\s*["']([^"']+)["']""",
)

# A browser resolves a module specifier against the full document URL, which
# clamps leading "../" segments at the origin root.  Joining against a bare
# path would instead leave them relative and mask a genuinely missing route.
_ORIGIN = "http://console.invalid"

_CONSOLES = (
    pytest.param(
        operator_server._STATIC_FILES,
        operator_server._STATIC_DIR,
        id="operator",
    ),
)


def test_observer_has_no_browser_console_assets() -> None:
    static_dir = Path(observer_server.__file__).with_name("static")

    assert not static_dir.exists() or not any(static_dir.iterdir())


def _specifiers(source: str) -> list[str]:
    return _IMPORT_SPECIFIER.findall(source)


@pytest.mark.parametrize(("static_files", "static_dir"), _CONSOLES)
def test_every_served_module_resolves_to_another_served_route(
    static_files: dict[str, tuple[str, str]],
    static_dir: Path,
) -> None:
    javascript_routes = {
        route: relative
        for route, (relative, _content_type) in static_files.items()
        if relative.endswith(".js")
    }
    assert javascript_routes, "console serves no JavaScript module"

    for route, relative in javascript_routes.items():
        source = (static_dir / relative).read_text(encoding="utf-8")
        for specifier in _specifiers(source):
            target = urlsplit(urljoin(f"{_ORIGIN}{route}", specifier))
            assert target.netloc == urlsplit(_ORIGIN).netloc, (
                f"{route} imports the off-origin specifier {specifier!r}"
            )
            assert target.path in static_files, (
                f"{route} imports {specifier!r}, which resolves to {target.path!r}; "
                "add that path to the console's static route table"
            )


@pytest.mark.parametrize(("static_files", "static_dir"), _CONSOLES)
def test_every_static_route_maps_to_a_readable_file(
    static_files: dict[str, tuple[str, str]],
    static_dir: Path,
) -> None:
    for route, (relative, content_type) in static_files.items():
        path = (static_dir / relative).resolve()
        assert path.is_file(), f"{route} maps to the missing file {path}"
        assert content_type.strip(), f"{route} has no Content-Type"
