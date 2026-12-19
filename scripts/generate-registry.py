#!/usr/bin/env python3
"""Generate registry.json for OtoDock/community-agents.

Walks every ``<slug>/agent.json`` and every app entry ``apps/<slug>/``,
validates the manifest fields, and emits a top-level ``registry.json``
summary that the platform's catalog endpoint serves.

An app entry needs the platform's template schema that describes entries
(``$defs/appEntry``, OtoDock 2.1): pass it with ``--schema FILE`` or
``OTODOCK_TEMPLATE_SCHEMA``. Without one, or with an older one, a catalog
that holds an entry is refused, so no entry is published before a platform
can read it. An entry's version and a template's pin of it follow that
schema's one release pattern.

A template names entries in ``apps.json``, each pinned by version,
signature and kind. The pin must be the entry's current release, the
template's ``platform_min_version`` at least 2.1.0 and each named entry's
own, and from 2.1.0 a template carries no app folder of its own.

Usage:
    python3 scripts/generate-registry.py             # write registry.json
    python3 scripts/generate-registry.py --check     # fail if stale
    python3 scripts/generate-registry.py --validate  # check every template,
                                                     # write and compare nothing
    python3 scripts/generate-registry.py --ci EVENT --repository OWNER/NAME [--against REV]
                                                     # the rule of validate.yml

A publish signs the public catalog's registry.json: it adds ``catalog``,
``sequence`` and ``signature`` at the top and ``files_sha256`` to each
template and app entry. The generator never writes them and ``--check``
compares without them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = REPO_ROOT / "registry.json"

REQUIRED_AGENT_JSON_FIELDS = {"slug", "display_name", "version"}
SLUG_REGEX = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")
HEX_COLOR_REGEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
APP_SLUG_REGEX = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
CHECK_NAME_REGEX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
APP_FOLDERS = (("apps", "agent"), ("user-apps", "user"))
# The catalog's folder of app entries: no template may take its name.
ENTRIES_DIR = "apps"
ENTRY_KINDS = ("agent", "user")
NEEDS_ENTRY_SCHEMA = "App entries need the 2.1 schema."
SIG_REGEX = re.compile(r"^[0-9a-f]{64}$")
# The first release that reads apps.json: a template that names apps needs
# it, and from it a template carries none.
NAMED_SINCE = "2.1.0"
MAX_APPS = 4
MAX_CHECKS = 8
NEVER_IN_AN_APP = ("node_modules", "data")
# The platform's app_sandbox.SERVER_ENTRIES (the maintainers' gate proves the two
# agree): an app whose folder holds one runs a server, which the install
# dialog says.
SERVER_ENTRIES = ("server/index.ts", "server/index.js")
# The guide an app brings for the agent (platform 2.1+): a file of its folder,
# so inside the signed tree, whose text the registry carries beside the app.
GUIDE_FILE = "GUIDE.md"
GUIDE_MAX_BYTES = 4096
# What an installer's consent may never cover on a copy seeded for someone
# else (each member approves such a copy on their own card): the calls to
# other apps made in the owner's name among them.
OWNER_ACTION_TYPES = {"mcp_tool", "fire_task"}
OWNER_METHODS = {"files.write"}
OWNER_BLOCKS = ("handlers", "steps", "inbound", "secrets", "bindings")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _version_key(version: str) -> tuple[int, int, int]:
    """``2.1.0`` as ``(2, 1, 0)``; anything else sorts as 0.0.0."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(version or ""))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)


def _release_regex(schema: dict) -> re.Pattern:
    """The schema's one release pattern (an entry's ``version``), which a
    template's pin of the entry follows too."""
    try:
        pattern = schema["$defs"]["appEntryJson"]["properties"]["version"]["pattern"]
    except (KeyError, TypeError) as exc:
        raise ValueError(NEEDS_ENTRY_SCHEMA) from exc
    return re.compile(pattern)


# ---------------------------------------------------------------------------
# Signatures — must stay byte-identical to the platform's
# proxy/storage/agents/template_sig.py (the maintainers' gate proves it against the
# platform's loader): the install dialog consents to what this file says
# an app or a check is, and the installer approves the tarball's copy only
# when the two agree.
# ---------------------------------------------------------------------------

def _canonical(doc) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _app_files(folder: Path, label: str) -> list[tuple[str, Path]]:
    """The files a release takes (the platform's ``walk_tree`` rule), as
    ``(relative path, file)`` sorted by path. A catalog app may not carry
    what a release drops: dotfiles, ``.env``, ``data/``, ``node_modules``,
    links — they are an error here, not a skip."""
    out: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(folder):
        root_p = Path(root)
        rel_root = root_p.relative_to(folder).as_posix()
        for d in sorted(dirs):
            if d.startswith(".") or d in NEVER_IN_AN_APP or (root_p / d).is_symlink():
                raise ValueError(f"{label}: {rel_root + '/' if rel_root != '.' else ''}{d} may not ship in an app")
        dirs.sort()
        for name in sorted(files):
            path = root_p / name
            if name.startswith(".") or path.is_symlink() or not path.is_file():
                raise ValueError(f"{label}: {rel_root + '/' if rel_root != '.' else ''}{name} may not ship in an app")
            out.append((f"{rel_root}/{name}" if rel_root and rel_root != "." else name, path))
    return out


def _tree_sha(files: list[tuple[str, Path]]) -> str:
    entries: dict[str, dict] = {}
    for rel, path in files:
        if rel == "app.json":
            continue
        data = path.read_bytes()
        entries[rel] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    return _sha256_text(json.dumps({"files": entries}, sort_keys=True, separators=(",", ":")))


def _template_app_sig(app_json, blueprint_json, tree: str) -> str:
    return _sha256_text(_canonical({"app_json": app_json, "blueprint": blueprint_json, "tree_sha": tree}))


def _check_sig(raw_doc: dict, script_sha256: str) -> str:
    return _sha256_text(_canonical({"doc": raw_doc, "script_sha256": script_sha256 or ""}))


def _needs_owner(doc: dict) -> bool:
    for a in doc.get("actions") or []:
        if not isinstance(a, dict):
            continue
        if a.get("type") in OWNER_ACTION_TYPES:
            return True
        if a.get("type") == "platform" and a.get("method") in OWNER_METHODS:
            return True
    for name in OWNER_BLOCKS:
        if doc.get(name):
            return True
    files = doc.get("files")
    return bool(isinstance(files, dict) and files.get("write"))


def _summarize_apps(slug_dir: Path) -> list[dict]:
    """The folder apps under ``apps/`` (shared) and ``user-apps/`` (one per
    member), with the documents the install dialog renders and the
    signature it consents to (CONTRIBUTING.md "apps/ and user-apps/")."""
    out: list[dict] = []
    seen: set[str] = set()
    for folder, visibility in APP_FOLDERS:
        root = slug_dir / folder
        if not root.is_dir():
            continue
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            if not (d / "app.json").is_file():
                continue
            label = f"{slug_dir.name}: {folder}/{d.name}"
            if d.is_symlink():
                raise ValueError(f"{label} is a link")
            if not APP_SLUG_REGEX.match(d.name):
                raise ValueError(f"{label}: the folder name must be 1-40 chars of [a-z0-9-]")
            if d.name in seen:
                raise ValueError(f"{label}: the slug is used by another app of this template")
            seen.add(d.name)
            out.append({"slug": d.name, **_summarize_app_folder(d, label, visibility, owner=slug_dir.name,
                                                                 name=d.name)})
            if len(out) > MAX_APPS:
                raise ValueError(f"{slug_dir.name}: at most {MAX_APPS} apps per template")
    return out


def _guide(d: Path, owner: str, name: str) -> str | None:
    """The text of an app's ``GUIDE.md``, the guide it brings for the agent;
    None when it has none. At most 4 KB of UTF-8."""
    path = d / GUIDE_FILE
    if not path.is_file():
        return None
    with path.open("rb") as fh:
        data = fh.read(GUIDE_MAX_BYTES + 1)
    if len(data) > GUIDE_MAX_BYTES:
        raise ValueError(f"{owner}: The guide of app {name} is larger than 4 KB.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{owner}: The guide of app {name} is not plain text.") from None


def _summarize_app_folder(d: Path, label: str, visibility: str, *, owner: str, name: str) -> dict:
    """One app folder (a template's ``apps/<slug>/``, or an entry's ``app/``):
    the documents the install dialog renders and the signature it consents to,
    and the app's guide when it has one. ``owner`` and ``name`` say whose app
    it is in a refusal."""
    app_json = _read_json(d / "app.json")
    if not isinstance(app_json, dict):
        raise ValueError(f"{label}/app.json must be an object")
    blueprint = None
    if (d / "blueprint.json").is_file():
        blueprint = _read_json(d / "blueprint.json")
        if not isinstance(blueprint, dict):
            raise ValueError(f"{label}/blueprint.json must be an object")
    files = _app_files(d, label)
    if not any(rel == "client/index.html" for rel, _ in files):
        raise ValueError(f"{label}: client/index.html is missing")
    tree = _tree_sha(files)
    guide = _guide(d, owner, name)
    req = app_json.get("requires") or {}
    return ({"guide": guide} if guide is not None else {}) | {
        "title": str(app_json.get("title") or "").strip()[:80],
        "visibility": visibility,
        "app_json": app_json,
        "blueprint_json": blueprint or None,
        "tree_sha": tree,
        "sig": _template_app_sig(app_json, blueprint or None, tree),
        "owner_approval": visibility == "user" and _needs_owner(app_json),
        "has_server": any(rel in SERVER_ENTRIES for rel, _ in files),
        "requires_mcps": [str(n) for n in (req.get("mcps") or []) if isinstance(n, str)]
        if isinstance(req, dict) else [],
    }


def _summarize_entry(entry_dir: Path, release: re.Pattern) -> dict:
    """One app entry (``apps/<slug>/``): ``entry.json``, ``README.md`` and the
    app in ``app/``. Its kind is part of what a consent names, so it is one
    of two words; its version follows ``release``, the schema's pattern; the
    platform's loader holds the rest of the schema."""
    label = f"{ENTRIES_DIR}/{entry_dir.name}"
    if entry_dir.is_symlink():
        raise ValueError(f"{label} is a link")
    entry = _read_json(entry_dir / "entry.json")
    if not isinstance(entry, dict):
        raise ValueError(f"{label}/entry.json must be an object")
    if entry.get("slug") != entry_dir.name or not SLUG_REGEX.match(entry_dir.name):
        raise ValueError(f"{label}/entry.json: slug must be the folder's name, 3-40 chars of [a-z0-9-]")
    version = entry.get("version")
    if not isinstance(version, str) or not release.fullmatch(version):
        raise ValueError(f"{label}/entry.json: version must be a release (MAJOR.MINOR.PATCH)")
    kind = entry.get("kind")
    if kind not in ENTRY_KINDS:
        raise ValueError(f"{label}/entry.json: kind must be agent (one for the team) or user (one for each member)")
    if not (entry_dir / "README.md").is_file():
        raise ValueError(f"{label}: README.md is missing")
    app_dir = entry_dir / "app"
    if app_dir.is_symlink() or not (app_dir / "app.json").is_file():
        raise ValueError(f"{label}: app/app.json is missing")
    app = _summarize_app_folder(app_dir, f"{label}/app", kind, owner=label, name=entry_dir.name)
    out = {
        "slug": entry_dir.name,
        "version": version,
        "kind": kind,
        "description": str(entry.get("description") or app["app_json"].get("description") or ""),
        "readme_url": f"./{label}/README.md",
        "picture_url": f"./{label}/picture.png" if (entry_dir / "picture.png").is_file() else None,
        "icon_url": f"./{label}/icon.png" if (entry_dir / "icon.png").is_file() else None,
        "required_mcps": [{"name": n} for n in app.pop("requires_mcps")],
        "category": entry.get("category", "productivity"),
        "tags": entry.get("tags") or [],
        "author": entry.get("author", "OtoDock"),
        "author_url": entry.get("author_url", "https://github.com/OtoDock"),
        "license": entry.get("license", "Apache-2.0"),
        "deprecated": bool(entry.get("deprecated", False)),
        **{k: v for k, v in app.items() if k != "visibility"},
    }
    for key in ("summary", "highlights", "platform_min_version"):
        if entry.get(key):
            out[key] = entry[key]
    return out


def _entries(schema_path: str) -> tuple[list[dict], re.Pattern | None]:
    """The catalog's app entries, refused unless the platform's schema that
    is handed describes them (a platform that cannot read them never
    gets one), and that schema's release pattern (None without entries)."""
    root = REPO_ROOT / ENTRIES_DIR
    if (root / "agent.json").exists():
        raise ValueError(f"a template may not be called {ENTRIES_DIR}: that folder holds the app entries")
    folders = sorted(d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")) if root.is_dir() else []
    if not folders:
        return [], None
    schema = _read_json(Path(schema_path)) if schema_path and Path(schema_path).is_file() else {}
    if "appEntry" not in (schema.get("$defs") or {}):
        raise ValueError(NEEDS_ENTRY_SCHEMA)
    release = _release_regex(schema)
    return [_summarize_entry(d, release) for d in folders], release


# What a template's registry item lists of a named app: today's apps[] shape
# (a 2.0.0 dialog keeps an item with an inline app_json), then the pin.
NAMED_ITEM_KEYS = ("title", "app_json", "blueprint_json", "tree_sha", "sig", "owner_approval", "has_server")


def _summarize_named(slug_dir: Path, entries: dict[str, dict], release: re.Pattern | None,
                     taken: set[str]) -> list[dict]:
    """The apps a template's ``apps.json`` names, each held to its pin: the
    entry exists in this catalog and the pin is its current version,
    signature and kind. ``taken`` holds the slugs already used on the agent
    (one namespace with the carried apps). Each item carries
    ``requires_mcps`` for the template to join, as a carried app does."""
    p = slug_dir / "apps.json"
    if not p.is_file():
        return []
    name_of = slug_dir.name
    doc = _read_json(p)
    if not isinstance(doc, dict):
        raise ValueError(f"{name_of}: apps.json must be an object")
    pins = doc.get("required") or []
    if not isinstance(pins, list):
        raise ValueError(f"{name_of}: apps.json 'required' must be a list")
    out: list[dict] = []
    for idx, raw in enumerate(pins):
        label = f"{name_of}: apps.json required[{idx}]"
        if not isinstance(raw, dict):
            raise ValueError(f"{label} must be an object")
        name, version, sig, kind = raw.get("name"), raw.get("version"), raw.get("sig"), raw.get("kind")
        slug = raw.get("slug") or name
        if not isinstance(name, str) or not SLUG_REGEX.fullmatch(name):
            raise ValueError(f"{label}: name must be an entry's name, 3-40 chars of [a-z0-9-]")
        if not isinstance(slug, str) or not SLUG_REGEX.fullmatch(slug):
            raise ValueError(f"{label}: slug must be 3-40 chars of [a-z0-9-]")
        if not isinstance(sig, str) or not SIG_REGEX.fullmatch(sig):
            raise ValueError(f"{label}: sig must be 64 lowercase hex characters")
        if kind not in ENTRY_KINDS:
            raise ValueError(f"{label}: kind must be agent (one for the team) or user (one for each member)")
        entry = entries.get(name)
        if entry is None:
            raise ValueError(f"{name_of}: apps.json names {name}, which is not an app entry of this catalog")
        if not isinstance(version, str) or release is None or not release.fullmatch(version):
            raise ValueError(f"{label}: version must be a release (MAJOR.MINOR.PATCH)")
        if (version, sig, kind) != (entry["version"], entry["sig"], entry["kind"]):
            raise ValueError(
                f"{name_of}: apps.json: the pin of {name} is not the entry's current release. Pin version "
                f"{entry['version']}, kind {entry['kind']} and sig {entry['sig']}.")
        if slug in taken:
            raise ValueError(f"{name_of}: apps.json: the slug {slug} is used by another app of this template")
        taken.add(slug)
        item = {"slug": slug, "visibility": kind, **{k: entry[k] for k in NAMED_ITEM_KEYS},
                "entry": name, "version": version, "kind": kind,
                "requires_mcps": [m["name"] for m in entry.get("required_mcps") or []]}
        if "guide" in entry:
            item["guide"] = entry["guide"]
        if entry.get("platform_min_version"):
            # The install holds the registry's floor for the app to its entry's.
            item["platform_min_version"] = entry["platform_min_version"]
        out.append(item)
    return out


def _app_floors(slug_dir: Path, floor: str, carried: list[dict], named: list[dict],
                entries: dict[str, dict]) -> None:
    """One form from 2.1: a template that names apps needs 2.1.0 and each
    named entry's own floor, and a template from 2.1.0 carries no app."""
    name_of = slug_dir.name
    if named and _version_key(floor) < _version_key(NAMED_SINCE):
        raise ValueError(f"{name_of}: a template that names apps needs platform_min_version {NAMED_SINCE} or later")
    for a in named:
        need = str(entries[a["entry"]].get("platform_min_version") or "")
        if need and _version_key(floor) < _version_key(need):
            raise ValueError(f"{name_of}: apps.json names {a['entry']}, which needs OtoDock {need}. "
                             f"Raise platform_min_version to {need} or later.")
    if carried and _version_key(floor) >= _version_key(NAMED_SINCE):
        a = carried[0]
        folder = "apps" if a["visibility"] == "agent" else "user-apps"
        raise ValueError(f"{name_of}: {folder}/{a['slug']}: from {NAMED_SINCE} a template names its apps in "
                         f"apps.json and carries none. Make the app an entry under {ENTRIES_DIR}/ and name it.")


def _summarize_checks(slug_dir: Path) -> list[dict]:
    """The agent checks under ``checks/<name>/`` with what consenting to
    each lets run; the platform validates the documents themselves."""
    root = slug_dir / "checks"
    if not root.is_dir():
        return []
    out: list[dict] = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        if not (d / "check.json").is_file():
            continue
        label = f"{slug_dir.name}: checks/{d.name}"
        if not CHECK_NAME_REGEX.match(d.name):
            raise ValueError(f"{label}: the folder name is the check's name (lowercase, digits, - and _)")
        doc = _read_json(d / "check.json")
        if not isinstance(doc, dict) or doc.get("name") != d.name:
            raise ValueError(f"{label}: check.json must be an object whose name is the folder's")
        script_name = (doc.get("script") or {}).get("run") if isinstance(doc.get("script"), dict) else None
        script_sha = ""
        if script_name:
            script_path = d / str(script_name)
            if not script_path.is_file() or script_path.is_symlink():
                raise ValueError(f"{label}: the script {script_name} is not in the check's folder")
            script_sha = hashlib.sha256(script_path.read_bytes()).hexdigest()
        handler = doc.get("handler") if isinstance(doc.get("handler"), dict) else {}
        out.append({
            "name": d.name,
            "description": str(doc.get("description") or "")[:500],
            "sections": [s for s in ("schema", "script", "handler", "judge") if doc.get(s)],
            "applies": list(doc.get("applies") or ["chats", "tasks", "delegations"]),
            "mandatory": bool(doc.get("mandatory")),
            "script": str(script_name or ""),
            "handler_app": str(handler.get("app") or ""),
            "script_sha256": script_sha,
            "sig": _check_sig(doc, script_sha),
        })
        if len(out) > MAX_CHECKS:
            raise ValueError(f"{slug_dir.name}: at most {MAX_CHECKS} checks per template")
    return out


def _validate_agent_json(slug_dir: Path) -> dict:
    p = slug_dir / "agent.json"
    if not p.is_file():
        raise ValueError(f"{slug_dir.name}: missing agent.json")
    data = _read_json(p)
    missing = REQUIRED_AGENT_JSON_FIELDS - data.keys()
    if missing:
        raise ValueError(f"{slug_dir.name}: agent.json missing fields {sorted(missing)}")
    if data["slug"] != slug_dir.name:
        raise ValueError(
            f"{slug_dir.name}: agent.json slug '{data['slug']}' must match folder name"
        )
    if not SLUG_REGEX.fullmatch(data["slug"]):
        raise ValueError(f"{slug_dir.name}: invalid slug")
    color = data.get("color", "")
    if color and not HEX_COLOR_REGEX.fullmatch(color):
        raise ValueError(f"{slug_dir.name}: invalid color {color!r}")
    return data


def _validate_mcps_json(slug_dir: Path) -> list[dict]:
    p = slug_dir / "mcps.json"
    if not p.is_file():
        raise ValueError(f"{slug_dir.name}: missing mcps.json")
    data = _read_json(p)
    required = data.get("required") or []
    if not isinstance(required, list):
        raise ValueError(f"{slug_dir.name}: mcps.json 'required' must be a list")
    for idx, raw in enumerate(required):
        if not isinstance(raw, dict) or not raw.get("name"):
            raise ValueError(
                f"{slug_dir.name}: mcps.json required[{idx}] must have a name"
            )
    return required


def _validate_skills_json(slug_dir: Path) -> list[dict]:
    p = slug_dir / "skills.json"
    if not p.is_file():
        return []
    data = _read_json(p)
    required = data.get("required") or []
    if not isinstance(required, list):
        raise ValueError(f"{slug_dir.name}: skills.json 'required' must be a list")
    for idx, raw in enumerate(required):
        if not isinstance(raw, dict) or not raw.get("name"):
            raise ValueError(
                f"{slug_dir.name}: skills.json required[{idx}] must have a name"
            )
    return required


def _require_persona_and_readme(slug_dir: Path, deprecated: bool) -> None:
    """Persona-file transition rule (platform 1.4 renamed prompt.md →
    agent.md): non-deprecated templates ship BOTH names, byte-identical —
    pre-1.4 platforms hard-require prompt.md while 1.4+ prefers agent.md.
    Deprecated (frozen) templates only need the name their era used.
    Drop the dual requirement once pre-1.4 installs stop mattering."""
    if not (slug_dir / "README.md").is_file():
        raise ValueError(f"{slug_dir.name}: missing README.md")
    agent_md = slug_dir / "agent.md"
    prompt_md = slug_dir / "prompt.md"
    if deprecated:
        if not (agent_md.is_file() or prompt_md.is_file()):
            raise ValueError(f"{slug_dir.name}: missing persona file")
        return
    for f in (agent_md, prompt_md):
        if not f.is_file():
            raise ValueError(
                f"{slug_dir.name}: missing {f.name} (non-deprecated templates "
                "ship agent.md AND prompt.md, byte-identical, during the "
                "1.3.x transition)"
            )
    if agent_md.read_bytes() != prompt_md.read_bytes():
        raise ValueError(
            f"{slug_dir.name}: agent.md and prompt.md differ — they must be "
            "byte-identical copies"
        )


def _summarize(slug_dir: Path, entries: dict[str, dict] | None = None,
               release: re.Pattern | None = None) -> dict:
    """Build one registry entry from one template directory; ``entries``
    are the catalog's app entries by name, which its ``apps.json`` names."""
    agent_json = _validate_agent_json(slug_dir)
    required_mcps = _validate_mcps_json(slug_dir)
    required_skills = _validate_skills_json(slug_dir)
    _require_persona_and_readme(
        slug_dir, bool(agent_json.get("deprecated", False)),
    )
    apps = _summarize_apps(slug_dir)
    named = _summarize_named(slug_dir, entries or {}, release, {a["slug"] for a in apps})
    _app_floors(slug_dir, str(agent_json.get("platform_min_version", "0.4.0")), apps, named, entries or {})
    apps += named
    if len(apps) > MAX_APPS:
        raise ValueError(f"{slug_dir.name}: at most {MAX_APPS} apps per template")
    checks = _summarize_checks(slug_dir)
    # An app's own MCP needs join the template's, as the installer's
    # cascade sees them (COMMUNITY-AGENTS-REGISTRY.md).
    known = {m.get("name") for m in required_mcps}
    for a in apps:
        for name in a.pop("requires_mcps"):
            if name not in known:
                required_mcps.append({"name": name})
                known.add(name)
    return {
        "slug": agent_json["slug"],
        "display_name": agent_json["display_name"],
        "description": agent_json.get("description", ""),
        "long_description_url": f"./{slug_dir.name}/README.md",
        "color": agent_json.get("color", "#6B7280"),
        "version": agent_json["version"],
        "category": agent_json.get("category", "productivity"),
        # Visibility mode (collaborative × default_scope). Shown in the install
        # UI so an operator knows how the agent relates to users before install.
        "collaborative": bool(agent_json.get("collaborative", True)),
        "default_scope": agent_json.get("default_scope", "user"),
        "tags": agent_json.get("tags") or [],
        "author": agent_json.get("author", "OtoDock"),
        "author_url": agent_json.get("author_url", "https://github.com/OtoDock"),
        "license": agent_json.get("license", "Apache-2.0"),
        "icon_url": f"./{slug_dir.name}/icon.png"
        if (slug_dir / "icon.png").is_file()
        else None,
        "readme_url": f"./{slug_dir.name}/README.md",
        "manifest_url": f"./{slug_dir.name}/agent.json",
        "required_mcps": required_mcps,
        "required_skills": required_skills,
        "has_triggers": (slug_dir / "triggers.json").is_file(),
        "has_tasks": (slug_dir / "tasks.json").is_file(),
        "has_notifications": (slug_dir / "notifications.json").is_file(),
        "has_setup": (slug_dir / "setup.md").is_file(),
        "has_user_setup": (slug_dir / "user-setup.md").is_file(),
        "has_context": (slug_dir / "context").is_dir(),
        # Folder apps and checks (platform 1.7+): the documents the install
        # dialog renders and the signatures it consents to.
        "has_apps": any(a["visibility"] == "agent" for a in apps),
        "has_user_apps": any(a["visibility"] == "user" for a in apps),
        "has_checks": bool(checks),
        "apps": apps,
        "checks": checks,
        "platform_min_version": agent_json.get("platform_min_version", "0.4.0"),
        "deprecated": bool(agent_json.get("deprecated", False)),
        "deprecation_note": agent_json.get("deprecation_note"),
    }


def build_registry(schema_path: str = "") -> dict:
    agents = []
    try:
        apps, release = _entries(schema_path)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    by_name = {e["slug"]: e for e in apps}
    for child in sorted(REPO_ROOT.iterdir()):
        if not child.is_dir():
            continue
        if child.name in (".git", ".github", "scripts", "node_modules", "venv", ENTRIES_DIR):
            continue
        if not (child / "agent.json").is_file():
            continue
        try:
            agents.append(_summarize(child, by_name, release))
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            sys.exit(2)
    return {
        "registry_version": "1",
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform_min_version": "0.4.0",
        "agents": agents,
        "apps": apps,
    }


# What a publish adds to registry.json and the generator never writes.
SIGNED_KEYS = ("catalog", "sequence", "signature")
FILES_KEY = "files_sha256"
CATALOG = "agents"
PUBLIC_REPO = "OtoDock/community-agents"


def _unsigned(doc: dict) -> dict:
    """The list without what a publish adds, and without `updated_at`."""
    out = {k: v for k, v in doc.items() if k not in SIGNED_KEYS and k != "updated_at"}
    for key, value in out.items():
        if isinstance(value, list):
            out[key] = [{k: v for k, v in e.items() if k != FILES_KEY} if isinstance(e, dict) else e
                        for e in value]
    return out


def _bytes_at(rev: str):
    import subprocess
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "show", f"{rev}:registry.json"], capture_output=True)
    return out.stdout if out.returncode == 0 else None


def _resolves(rev: str):
    import subprocess
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "-q", "--verify", f"{rev}^{{commit}}"],
                         capture_output=True)
    return out.returncode == 0


def _signed_problem(doc: dict, base):
    """Why a list pushed to the public catalog is not one a publish wrote:
    its catalog, a number above its base's, a signature of two strings."""
    if doc.get("catalog") != CATALOG:
        return f"`catalog` is not {CATALOG!r}"
    sequence = doc.get("sequence")
    if type(sequence) is not int or sequence < 1:
        return "`sequence` is not a whole number of 1 or more"
    before = (base or {}).get("sequence")
    if type(before) is int and sequence <= before:
        return f"`sequence` {sequence} is not above the base's {before}"
    signature = doc.get("signature")
    if not (isinstance(signature, dict) and set(signature) == {"key_id", "ed25519"}
            and all(isinstance(v, str) for v in signature.values())):
        return "`signature` is not an object of two strings"
    return None


def _stale(registry: dict):
    if not REGISTRY_PATH.is_file():
        return "registry.json missing"
    existing = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    if _unsigned(existing) != _unsigned(registry):
        return "registry.json is stale — run scripts/generate-registry.py"
    return None


def _public_ci(event: str, against, registry: dict) -> int:
    """In the public catalog a publish writes registry.json: a pull request
    leaves it as its base had it, and a push to main keeps its signature."""
    current = REGISTRY_PATH.read_bytes() if REGISTRY_PATH.is_file() else None
    if event == "pull_request":
        if not against or not _resolves(against):
            print("The pull request's base could not be read, so registry.json cannot be compared with it.",
                  file=sys.stderr)
            return 1
        if _bytes_at(against) != current:
            print("registry.json is written by a publish. Leave it out of the pull request.", file=sys.stderr)
            return 1
        print(f"every entry is valid ({len(registry['agents'])} agents); registry.json is left to the publish")
        return 0
    stale = _stale(registry)
    if stale:
        print(stale, file=sys.stderr)
        return 1
    base_bytes = _bytes_at(against) if against else None
    try:
        base = json.loads(base_bytes) if base_bytes else None
    except ValueError:
        base = None
    problem = _signed_problem(json.loads(current or b"{}"), base)
    if problem:
        print(f"This list has no signature. Only a publish changes registry.json ({problem}).", file=sys.stderr)
        return 1
    print("registry.json is current and signed")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check", action="store_true",
        help="Fail with exit code 1 if registry.json is stale",
    )
    parser.add_argument("--validate", action="store_true", help="Check every template; write and compare nothing.")
    parser.add_argument("--ci", metavar="EVENT", help="The rule of validate.yml for a GitHub event.")
    parser.add_argument("--repository", metavar="OWNER/NAME", help="With --ci: the repository it runs in.")
    parser.add_argument("--against", metavar="REV", help="With --ci: the base revision.")
    parser.add_argument(
        "--schema", default=os.environ.get("OTODOCK_TEMPLATE_SCHEMA", ""),
        help="The platform's template schema; app entries need one that describes them",
    )
    args = parser.parse_args()

    registry = build_registry(args.schema)

    if args.ci and args.repository == PUBLIC_REPO:
        return _public_ci(args.ci, args.against, registry)
    if args.validate:
        print(f"every template is valid ({len(registry['agents'])} agents)")
        return 0
    if args.check or args.ci:
        stale = _stale(registry)
        if stale:
            print(stale, file=sys.stderr)
            return 1
        return 0

    REGISTRY_PATH.write_text(
        json.dumps(registry, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {REGISTRY_PATH} with {len(registry['agents'])} agent(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
