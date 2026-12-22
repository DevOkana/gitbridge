"""Interactive console: first-run wizard and settings menu.

The wizard only runs when there is no configuration.  Nothing is written
until every answer has been validated, so an interrupted setup leaves no trace.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
import urllib.parse
from dataclasses import asdict, replace
from typing import Any, Callable

from . import background, log
from .bootstrap import audit_existing_repo
from .config import (
    REPO_NAME_RE, Config, ForgejoConfig, GitHubConfig, SafetyConfig, StorageConfig, SyncConfig, load_config,
)
from .doctor import WRITE_SCOPES
from .errors import ConfigError, GitBridgeError
from .forgejo import ForgejoClient
from .github import GitHubClient
from .security import Secret, UrlPolicy, ensure_private_dir, is_loopback, read_secret_file
from .state import State

GITHUB_API = "https://api.github.com"


# --------------------------------------------------------------- terminal io
def say(text: str = "") -> None:
    print(text)


def ask(question: str, default: str = "") -> str:
    answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip()
    return answer or default


def ask_yes(question: str, default: bool) -> bool:
    while True:
        answer = input(f"{question} [{'S/n' if default else 's/N'}]: ").strip().lower()
        if not answer:
            return default
        if answer in ("s", "si", "sí", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        say("  Responde s o n.")


def choose(question: str, options: list[str], default: int = 1) -> int:
    for number, option in enumerate(options, 1):
        say(f"  {number}) {option}")
    while True:
        answer = ask(question, str(default))
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer)
        say(f"  Escribe un número del 1 al {len(options)}.")


def parse_selection(text: str, names: list[str]) -> list[str]:
    """``1,3-5,repo`` -> repository names, in list order."""
    by_name = {name.lower(): i for i, name in enumerate(names)}
    picked: set[int] = set()
    for part in text.replace(",", " ").split():
        low, dash, high = part.partition("-")
        if part.lower() in by_name:
            picked.add(by_name[part.lower()])
        elif part.isdigit() or (dash and low.isdigit() and high.isdigit()):
            first, last = int(low), int(high) if dash else int(low)
            if not 1 <= first <= last <= len(names):
                raise ValueError(f"{part} está fuera de la lista")
            picked.update(range(first - 1, last))
        else:
            raise ValueError(f"no conozco {part!r}")
    if not picked:
        raise ValueError("elige al menos un repositorio")
    return [names[i] for i in sorted(picked)]


# --------------------------------------------------------------- persistence
def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False).replace("\x7f", "\\u007F")


def dump_config(config: Config) -> str:
    lines = ["# Generado por `gitbridge config`. Los tokens están en ficheros aparte."]
    data = asdict(config)
    for section in ("github", "forgejo", "storage", "safety", "sync", "refs"):
        lines += ["", f"[{section}]"] + [f"{k} = {_toml(v)}" for k, v in data[section].items()]
    if config.local_names:
        lines += ["", "[local_names]"] + [f"{_toml(k)} = {_toml(v)}" for k, v in sorted(config.local_names.items())]
    lines += ["", "[schedule]", f"every = {_toml(config.schedule)}", ""]
    return "\n".join(lines)


def _write_private(path: str, text: str) -> None:
    ensure_dir = os.path.dirname(path)
    os.makedirs(ensure_dir, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(text)
    os.replace(tmp, path)


def save_config(config: Config) -> Config:
    _write_private(config.path, dump_config(config))
    return load_config(config.path)


def data_dir(config: Config) -> str:
    return os.path.dirname(config.storage.state_db)


# --------------------------------------------------------------- connections
def _policy(url: str) -> UrlPolicy:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return UrlPolicy(hosts=frozenset({host}), allow_http_loopback=is_loopback(host))


def ask_token(service: str) -> Secret:
    say("  Pega el token (no se verá) o la ruta de un fichero que lo contenga.")
    while True:
        value = getpass.getpass(f"  Token de {service}: ").strip()
        path = os.path.expanduser(value)
        try:
            if value.startswith(("/", "~")):
                secret = read_secret_file(path)
                assert secret is not None
                return secret
            if value:
                return Secret(value)
        except GitBridgeError as exc:
            say(f"  {exc}")
            continue
        say("  Hace falta un token.")


def connect_github(api_url: str) -> tuple[Secret, GitHubClient, str]:
    say("  Permisos necesarios, solo lectura: Metadata, Contents, Issues y Pull requests.")
    while True:
        token = ask_token("GitHub")
        client = GitHubClient(api_url, token, policy=_policy(api_url), max_retries=1)
        try:
            response = client.get_authenticated_user_response()
        except GitBridgeError as exc:
            say(f"  GitHub no lo acepta: {exc}")
            continue
        login = response.json()["login"]
        scopes = {s.strip() for s in response.header("x-oauth-scopes").split(",") if s.strip()}
        risky = sorted(s for s in scopes if s in WRITE_SCOPES or s.startswith(("write:", "delete:", "admin:")))
        if risky:
            say(f"  AVISO: este token puede escribir en GitHub ({', '.join(risky)}).")
            say("  GitBridge solo lee, pero si alguien roba el token tendría esos permisos.")
            if not ask_yes("  ¿Usarlo de todas formas?", False):
                continue
        say(f"  Conectado como {login}.")
        return token, client, login


def pick_owner(client: GitHubClient, login: str) -> str:
    try:
        orgs = client.list_user_orgs()
    except GitBridgeError:  # fine-grained tokens may not list them
        orgs = []
    accounts = [login] + [o for o in orgs if o.lower() != login.lower()]
    number = choose(
        "¿Qué cuenta de GitHub quieres replicar?",
        [f"{login} (tu cuenta)"] + [f"{o} (organización)" for o in accounts[1:]] + ["Otra: escribir el nombre"],
    )
    if number <= len(accounts):
        return accounts[number - 1]
    while True:
        wanted = ask("  Usuario u organización de GitHub")
        if wanted:
            # GitHub's own spelling, whatever the case typed here.
            return client.get_account(wanted)["login"]


def pick_repos(
    client: GitHubClient, owner: str, current: Config | None = None
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Return (all repositories, allowlist, names that will be replicated now)."""
    say("  Leyendo repositorios...")
    repos = sorted(client.iter_owner_repos(owner), key=lambda r: r["name"].lower())
    if not repos:
        raise GitBridgeError(f"GitHub no muestra ningún repositorio de {owner} con este token", code="no_repos")
    names = [r["name"] for r in repos]
    selected = {n.lower() for n in current.safety.repo_allowlist} if current else set()
    default = 2 if current and not current.safety.allow_all else 1
    if choose(
        "¿Qué quieres replicar?",
        [f"Todo {owner}: los {len(repos)} de ahora y los que se creen después", "Solo los que yo elija"],
        default,
    ) == 1:
        return True, (), tuple(names)
    for number, repo in enumerate(repos, 1):
        mark = "*" if repo["name"].lower() in selected else " "
        kind = "privado" if repo.get("private") else "público"
        say(f" {mark}{number:3}) {repo['name']} ({kind}, {repo.get('size', 0) / 1024:.1f} MB)")
    while True:
        answer = ask("Números, rangos o nombres (por ejemplo 1,4-6)", ", ".join(
            n for n in names if n.lower() in selected
        ))
        try:
            picked = parse_selection(answer, names)
        except ValueError as exc:
            say(f"  {exc}.")
            continue
        return False, tuple(picked), tuple(picked)


def pick_existing(
    forgejo: ForgejoClient, owner: str, names: tuple[str, ...], mapped: frozenset[str] = frozenset()
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Decide about repositories that already exist in Forgejo.

    Returns (names to link, GitHub name -> new Forgejo name).  Anything not
    decided is skipped and stays untouched.
    """
    local = {r["name"].lower(): r["name"] for r in forgejo.iter_owner_repos(owner)}
    existing = [n for n in names if n.lower() in local and n.lower() not in mapped]
    if not existing:
        return (), {}
    say(f"\nYa existen en {owner} con el mismo nombre: {', '.join(existing)}")
    if len(existing) > 1 and choose("¿Qué hago con ellos?", ["Saltarlos todos", "Decidir uno a uno"]) == 1:
        return (), {}
    link: list[str] = []
    renamed: dict[str, str] = {}
    for name in existing:
        try:
            audit = audit_existing_repo(forgejo, owner, local[name.lower()])
        except GitBridgeError as exc:
            audit = {"blocked": f"no se puede revisar ({exc})", "webhooks": 0, "private": True, "repo": {}}
        say(f"\n{name}" + (f": no se puede vincular: {audit['blocked']}" if audit["blocked"] else ""))
        options = ["Saltarlo y no tocarlo", "Crear la réplica con otro nombre"]
        if not audit["blocked"]:
            options.append("Vincularlo: conserva lo tuyo y añade las ramas upstream/*")
        answer = choose("¿Qué hago?", options)
        if answer == 2:
            while True:
                wanted = ask("  Nombre nuevo", f"{name}-github")
                taken = set(local) | {n.lower() for n in names} | {v.lower() for v in renamed.values()}
                if REPO_NAME_RE.match(wanted) and wanted.lower() not in taken:
                    renamed[name] = wanted
                    break
                say("  Ese nombre no es válido o ya está en uso.")
        elif answer == 3:
            effects = []
            if audit["repo"].get("has_actions"):
                effects.append("se desactivarán sus Actions")
            if not audit["private"]:
                effects.append("pasará a ser privado")
            if audit["webhooks"]:
                effects.append(f"sus {audit['webhooks']} webhooks activos recibirán los cambios importados")
            if not effects or ask_yes(f"  Ojo: {'; '.join(effects)}. ¿Seguir?", False):
                link.append(name)
    return tuple(link), renamed


def connect_forgejo(github_owner: str = "") -> tuple[Secret, ForgejoConfig]:
    while True:
        url = ask("  Dirección de Forgejo (https://...)").rstrip("/")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname:
            break
        if parsed.scheme == "http" and is_loopback(parsed.hostname or ""):
            break
        say("  Tiene que ser https:// (http:// solo vale para este mismo equipo).")
    ca_file = ""
    if parsed.scheme == "https":
        ca_file = os.path.expanduser(ask("  Certificado de tu CA privada (vacío si no usas)"))
    while True:
        token = ask_token("Forgejo")
        try:
            client = ForgejoClient(url, token, policy=_policy(url), ca_file=ca_file, max_retries=1)
            login = client.get_authenticated_user()["login"]
            orgs = client.list_user_orgs()
            break
        except (GitBridgeError, OSError) as exc:
            say(f"  No he podido entrar en Forgejo: {exc}")
            if parsed.scheme == "https":
                ca_file = os.path.expanduser(ask("  Certificado de tu CA privada", ca_file))
    say(f"  Conectado como {login}.")
    names = sorted((o.get("username") or o["name"] for o in orgs), key=str.lower)
    # Suggest the destination that looks like the GitHub account.
    names.sort(key=lambda n: n.lower() != github_owner.lower())
    options = [f"{n} (organización)" for n in names] + [f"{login} (cuenta personal)", "Crear una organización nueva"]
    suggested = 1 if names or login.lower() == github_owner.lower() else 2
    while True:
        number = choose("¿Dónde se guardan las réplicas?", options, suggested)
        if number <= len(names):
            organization = names[number - 1]
        elif number == len(names) + 1:
            organization = login
            say("  AVISO: el token es de tu propia cuenta, así que Forgejo no podrá distinguir lo que")
            say("  haces tú de lo importado, ni protegerte de editar las ramas upstream/*.")
            say("  Es más seguro un usuario aparte para GitBridge y una organización.")
        else:
            wanted = ask("  Nombre de la nueva organización privada", github_owner)
            try:
                organization = client.create_org(wanted)["username"]
            except GitBridgeError as exc:
                say(f"  No se ha podido crear: {exc}")
                continue
        if not github_owner or organization.lower() == github_owner.lower():
            break
        if ask_yes(f"  Los nombres no coinciden: GitHub/{github_owner} → Forgejo/{organization}. ¿Es correcto?", True):
            break
    return token, ForgejoConfig(url=url, organization=organization, ca_file=ca_file)


def pick_schedule(current: str = background.DEFAULT_SCHEDULE) -> str:
    keys = list(background.PRESETS)
    labels = [background.PRESETS[k][1].capitalize() for k in keys] + ["Otra (por ejemplo 45m u 8h)"]
    number = choose("¿Cada cuánto se sincroniza?", labels, keys.index(current) + 1 if current in keys else len(labels))
    if number <= len(keys):
        return keys[number - 1]
    while True:
        try:
            return background.validate_schedule(ask("  Intervalo", current if current not in keys else "").lower())
        except ConfigError:
            say("  Escribe un número seguido de m o h; mínimo 5m.")


# --------------------------------------------------------------- wizard
def run_wizard(config_path: str, *, api_url: str = GITHUB_API) -> Config:
    config_path = os.path.abspath(config_path)
    base = os.path.dirname(config_path)
    data = os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "gitbridge"
    )
    say("GitBridge no está configurado. Son cuatro pasos; no se guarda nada hasta el final.")
    say("\n1/4  GitHub (origen, solo lectura)")
    gh_token, client, login = connect_github(api_url)
    while True:
        try:
            owner = pick_owner(client, login)
            everything, names, replicated = pick_repos(client, owner)
            break
        except GitBridgeError as exc:
            say(f"  {exc}")
    say("\n2/4  Forgejo (destino)")
    fj_token, forgejo = connect_forgejo(owner)
    link, renamed = pick_existing(
        ForgejoClient(forgejo.url, fj_token, policy=_policy(forgejo.url), ca_file=forgejo.ca_file, max_retries=1),
        forgejo.organization, replicated,
    )
    say("\n3/4  Periodicidad")
    schedule = pick_schedule()

    secrets = os.path.join(base, "secrets")
    config = Config(
        github=GitHubConfig(
            organization=owner, api_url=api_url, token_file=os.path.join(secrets, "github-token")
        ),
        forgejo=replace(forgejo, token_file=os.path.join(secrets, "forgejo-token")),
        storage=StorageConfig(
            state_db=os.path.join(data, "state.sqlite3"),
            git_cache=os.path.join(data, "git"),
            archive_dir=os.path.join(data, "archive"),
        ),
        # Choosing the repositories here is the explicit authorization.
        safety=SafetyConfig(
            allow_all=everything, auto_create_new_repos=True, repo_allowlist=names,
            allow_adoption=bool(link), adopt_repos=link,
        ),
        local_names=renamed,
        # Slightly under a day, so a daily timer never skips it.
        sync=SyncConfig(reconcile_interval_seconds=82800),
        schedule=schedule,
        path=config_path,
    )
    say("\n4/4  Resumen")
    show_settings(config)
    if not ask_yes("¿Guardar?", True):
        raise GitBridgeError("configuración cancelada; no se ha guardado nada", code="cancelled")
    ensure_private_dir(secrets)
    ensure_private_dir(data)
    _write_private(config.github.token_file, gh_token.reveal() + "\n")
    _write_private(config.forgejo.token_file, fj_token.reveal() + "\n")
    config = save_config(config)
    say(f"Guardado en {config.path}")
    if ask_yes("¿Dejarlo funcionando en segundo plano?", True):
        turn_on(config)
    if ask_yes("¿Hacer ahora la primera sincronización?", True):
        sync_now(config)
    say("\nPara cambiar algo más adelante: gitbridge config")
    return config


# --------------------------------------------------------------- actions
def turn_on(config: Config) -> None:
    try:
        background.enable(config.path, data_dir(config), config.schedule)
    except (GitBridgeError, OSError) as exc:
        say(f"No se ha podido activar el segundo plano: {exc}")
        return
    say(f"Segundo plano activado: {background.describe_schedule(config.schedule)}.")
    if not background.stays_after_logout():
        say("Funciona mientras tengas la sesión abierta. Para que siga también al cerrarla:")
        say(f"  loginctl enable-linger {getpass.getuser()}")
    say(f"Registro: {background.log_command()}")


def friendly_log(record: dict[str, Any]) -> None:
    event = record["event"]
    if event == "repo_create":
        say(f"  {record['repo']}: creando en Forgejo...")
    elif event == "repo_sync_start":
        say(f"  {record['repo']}: sincronizando...")
    elif record["level"] == "error" and event != "repo_sync_done":
        say(f"  {event}: {record.get('error', '')}")


def sync_now(config: Config) -> bool:
    from .cli import run_sync

    log.sink = friendly_log
    try:
        results = run_sync(config, selected=True, apply=True, force=True)
    except GitBridgeError as exc:
        say(f"No se ha podido sincronizar: {exc}")
        return False
    finally:
        log.sink = None
    say(render_results(results))
    from .service import has_errors

    return not has_errors(results)


def render_results(results: dict[str, Any]) -> str:
    if not results:
        return "No hay ningún repositorio que sincronizar."
    lines = []
    for name, result in results.items():
        problem = result.get("error") or "; ".join(result.get("errors") or [])
        streams = result.get("streams") or {}
        refs, pulls = streams.get("refs") or {}, streams.get("pulls") or {}
        if result.get("skipped"):
            lines.append(f"  --     {name}: {result['skipped']}")
            continue
        summary = (
            f"{refs.get('branches', 0)} ramas y {refs.get('tags', 0)} tags al día, "
            f"{pulls.get('created', 0)} PR creadas, {pulls.get('updated', 0)} actualizadas, "
            f"{pulls.get('archived', 0)} archivadas, "
            f"{(streams.get('comments') or {}).get('processed', 0)} comentarios"
        )
        lines.append(f"  {'ERROR' if problem else 'OK':6} {name}: {problem or summary}")
    return "\n".join(lines)


def show_settings(config: Config) -> None:
    chosen = "todos, incluidos los nuevos" if config.safety.allow_all else ", ".join(config.safety.repo_allowlist)
    say(f"  GitHub:       {config.github.organization}")
    say(f"  Repositorios: {chosen or 'ninguno'}")
    say(f"  Forgejo:      {config.forgejo.url}/{config.forgejo.organization}")
    if config.safety.adopt_repos:
        say(f"  Vinculados:   {', '.join(config.safety.adopt_repos)}")
    if config.local_names:
        say("  Otro nombre:  " + ", ".join(f"{k} → {v}" for k, v in sorted(config.local_names.items())))
    say(f"  Periodicidad: {background.describe_schedule(config.schedule)}")


def show_status(config: Config) -> None:
    show_settings(config)
    active = background.is_active()
    say(f"  2.º plano:    {'activo' if active else 'parado'}" + (f" (próxima: {background.next_run()})" if active else ""))
    if not os.path.exists(config.storage.state_db):
        say("  Todavía no se ha sincronizado.")
        return
    with State(config.storage.state_db) as state:
        rows = [r for r in state.list_repos() if r.get("local_repo_id")]
        runs = [r for r in state.last_runs(20) if r["command"] == "sync"]
        conflicts = len(state.list_conflicts())
    if runs:
        say(f"  Última vez:   {runs[0]['finished_at'] or 'en curso'} ({runs[0]['status']})")
    say(f"  Replicados:   {len(rows)} repositorios, {conflicts} conflictos abiertos")
    for row in rows:
        if row.get("last_error"):
            say(f"    ERROR {row['gh_name']}: {row['last_error']}")
    if conflicts:
        say("  Para verlos: gitbridge conflicts")


def run_menu(config: Config) -> None:
    while True:
        say("\nGitBridge")
        show_status(config)
        active = background.is_active()
        say()
        number = choose(
            "Opción",
            [
                "Salir", "Sincronizar ahora", "Cambiar repositorios", "Cambiar periodicidad",
                "Cambiar token de GitHub", "Cambiar token de Forgejo",
                "Parar el segundo plano" if active else "Activar el segundo plano", "Diagnóstico",
            ],
        )
        if number == 1:
            return
        actions: dict[int, Callable[[], Config | None]] = {
            2: lambda: sync_now(config) and None,
            3: lambda: _change_repos(config),
            4: lambda: _change_schedule(config, active),
            5: lambda: _change_github_token(config),
            6: lambda: _change_forgejo_token(config),
            7: lambda: background.disable() if active else turn_on(config),
            8: lambda: _diagnose(config),
        }
        try:
            config = actions[number]() or config
        except GitBridgeError as exc:
            say(f"  {exc}")


def _change_repos(config: Config) -> Config:
    client = GitHubClient(
        config.github.api_url, config.github_token(), policy=_policy(config.github.api_url), max_retries=1
    )
    everything, names, replicated = pick_repos(client, config.github.organization, config)
    with State(config.storage.state_db) as state:
        mapped = frozenset(r["gh_name"].lower() for r in state.list_repos() if r.get("local_repo_id"))
    forgejo = ForgejoClient(
        config.forgejo.url, config.forgejo_token(), policy=_policy(config.forgejo.url),
        ca_file=config.forgejo.ca_file, max_retries=1,
    )
    link, renamed = pick_existing(forgejo, config.forgejo.organization, replicated, mapped)
    # Decisions about repositories already in use must survive.
    keep = tuple(n for n in config.safety.adopt_repos if n.lower() in mapped)
    renamed = {**{k: v for k, v in config.local_names.items() if k.lower() in mapped}, **renamed}
    say("  Los que quites dejan de actualizarse, pero sus copias en Forgejo se conservan.")
    return save_config(replace(
        config,
        safety=replace(
            config.safety, allow_all=everything, repo_allowlist=names,
            allow_adoption=config.safety.allow_adoption or bool(link), adopt_repos=keep + link,
        ),
        local_names=renamed,
    ))


def _change_schedule(config: Config, active: bool) -> Config:
    config = save_config(replace(config, schedule=pick_schedule(config.schedule)))
    if active:
        turn_on(config)
    return config


def _change_github_token(config: Config) -> None:
    token, client, _ = connect_github(config.github.api_url)
    next(client.iter_owner_repos(config.github.organization), None)
    _write_private(config.github.token_file, token.reveal() + "\n")
    say("  Token de GitHub cambiado.")


def _change_forgejo_token(config: Config) -> None:
    token = ask_token("Forgejo")
    client = ForgejoClient(
        config.forgejo.url, token, policy=_policy(config.forgejo.url),
        ca_file=config.forgejo.ca_file, max_retries=1,
    )
    client.check_owner(config.forgejo.organization)
    _write_private(config.forgejo.token_file, token.reveal() + "\n")
    say("  Token de Forgejo cambiado.")


def _diagnose(config: Config) -> None:
    from .cli import runtime_for
    from .doctor import run_doctor

    with runtime_for(config, dry_run=True) as rt:
        for check in run_doctor(rt)["checks"]:
            say(f"  {check['status'].upper():5} {check['name']}: {check['detail']}")


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()
