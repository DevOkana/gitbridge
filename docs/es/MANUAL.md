# Manual de GitBridge

[English](../en/MANUAL.md) · **Español**

Este documento explica **cómo funciona** GitBridge por dentro, **qué
hace cada comando**, **cómo se configura** y **cómo interpretar** su estado. Para
el despliegue y la recuperación paso a paso, ver [Operación](OPERATIONS.md).

## 1. Qué es y qué problema resuelve

GitBridge mantiene una réplica continua, activa y editable de una cuenta u
organización de GitHub en una instancia privada de Forgejo:

- **GitHub se lee, nunca se escribe.** No hay publicador, ni token de escritura
  externo, ni comando que haga push a GitHub.
- **Forgejo es donde se trabaja.** Los repositorios destino son repositorios
  normales (no espejos), privados, editables.
- **Las PR se importan como PR nativas**, no como issues disfrazados.
- **La actividad local manda.** Comentarios, revisiones, ramas, commits, tags y
  cambios de estado hechos en Forgejo nunca se borran ni se sobrescriben.

## 2. Modelo mental

```
                 (solo GET/HEAD, git fetch)
 GitHub  ──────────────────────────────────┐
   │                                        │
   │ REST: repos, issues, PR, comments,      │ Git: refs/heads, refs/tags,
   │       reviews, labels, milestones      │      refs/pull/N/head
   ▼                                        ▼
 discovery ──> SQLite (mapping, checkpoints, pending_ops, conflicts, payloads)
   │                                        │
   │                                        │ Git: push refs/upstream/* (lease)
   ▼                                        ▼
 issues.py / pulls.py ── REST (escritura) ──> Forgejo (repo normal y privado)
   │
   └── marcadores de procedencia + tres vías (title/body/base/milestone)
```

Cada ejecución del servicio recorre, por repositorio:

1. **refs** (Git): ramas, tags y heads de PR.
2. **issues**: issues (las PR se filtran y van por su flujo).
3. **pulls**: PR nativas.
4. **comments**: comentarios de conversación de issues y PR.
5. **releases** (opcional).
6. **reconcile** (una vez al día): enumeración completa no destructiva.

Cada bloque tiene su propio checkpoint y su propio aislamiento de errores: un
fallo en un repositorio o stream no detiene a los demás.

## 3. Principios de seguridad

- El cliente GitHub solo admite `GET`/`HEAD`; cualquier otro método se rechaza
  **antes** de abrir la conexión.
- Los redirects solo van a hosts permitidos y eliminan `Authorization` al
  cambiar de host.
- TLS siempre verificado (CA del sistema o `forgejo.ca_file`). Nunca `-k` ni
  `verify=False`. HTTP en claro solo se acepta en loopback (pruebas).
- Git sin shell, con entorno controlado, `http.followRedirects=false`,
  protocolos restringidos, hooks desactivados y submódulos desactivados.
- Los tokens se leen de ficheros `0600`; se rechazan permisos más amplios. No
  aparecen en argumentos, URLs, logs ni en la base de datos.
- `safety.allow_remote_writes=true` (o ejecución de workflows) se rechaza al
  cargar la configuración.

## 4. Instalación y layout en disco

```bash
deploy/install.sh            # dry-run: solo imprime lo que haría
sudo deploy/install.sh --apply
```

Rutas en un servidor (la instalación de usuario usa `~/.config/gitbridge`,
`~/.local/share/gitbridge` y `~/.local/bin/gitbridge`):

| Ruta | Contenido |
|---|---|
| `/opt/gitbridge` | código instalado |
| `/usr/local/bin/gitbridge` | wrapper ejecutable |
| `/etc/gitbridge/config.toml` | configuración (nunca se sobrescribe) |
| `/etc/gitbridge/secrets/` | tokens `0600` |
| `/var/lib/gitbridge/state.sqlite3` | estado SQLite |
| `/var/lib/gitbridge/git/<gh_repo_id>.git` | cache bare por repositorio |
| `/var/lib/gitbridge/archive/<gh_repo_id>/<kind>/<id>.json` | payloads archivados |
| `/var/lib/gitbridge/runtime/` | HOME y askpass temporales del servicio |
| `/var/lib/gitbridge/state.sqlite3.lock` | lock exclusivo de proceso |

El instalador no arranca ni habilita servicios y no toca una configuración
existente.

## 5. Configuración

`config.example.toml` es la plantilla. Todas las claves disponibles:

### `[github]`

| Clave | Por defecto | Significado |
|---|---|---|
| `organization` | — (obligatoria) | Usuario u organización que se replica |
| `api_url` | `https://api.github.com` | Base de la API REST |
| `git_host` | `github.com` | Host Git de origen |
| `token_file` | — | Fichero `0600` con el PAT fine-grained de lectura |
| `include_private` | `true` | Incluir repos privados (requiere permisos) |

### `[forgejo]`

| Clave | Por defecto | Significado |
|---|---|---|
| `url` | — (obligatoria) | URL de la instancia, p. ej. `https://forgejo.example.lan` |
| `organization` | — (obligatoria) | Destino: una organización, o el usuario dueño del token |
| `token_file` | — | Token del bot |
| `ca_file` | `""` | CA privada si no está en el almacén del sistema |
| `private_by_default` | `true` | Los repos creados son privados |

### `[storage]`

`state_db`, `git_cache`, `archive_dir`: base de datos, cache Git y archivo.
Los directorios se crean con `0700`; la base de datos con `0600`.

### `[safety]`

| Clave | Por defecto | Efecto |
|---|---|---|
| `allow_all` | `false` | Autoriza todos los repos, ignorando la allowlist |
| `auto_create_new_repos` | `false` | `sync --selected/--all` da de alta los repos autorizados que falten |
| `allow_pr_rewrite` | `false` | Permite actualizar PR rebasadas (ver «Conflictos») |
| `allow_adoption` | `false` | Habilita `adopt` sobre repos existentes |
| `allow_remote_writes` | `false` | **Debe ser false**; true se rechaza |
| `allow_deletes` | `false` | Borrados: no soportado |
| `allow_workflow_execution` | `false` | Debe ser false; true se rechaza |
| `require_private_destination` | `true` | Bloquea repos destino públicos |
| `repo_allowlist` | `[]` | Repos autorizados para bootstrap/sync |
| `adopt_repos` | `[]` | Repos ya existentes en Forgejo que `sync --selected/--all` puede vincular (con `allow_adoption`) |

### `[sync]`

| Clave | Por defecto | Efecto |
|---|---|---|
| `code_interval_seconds` | 120 | Frecuencia mínima del stream de refs Git |
| `metadata_interval_seconds` | 120 | Issues, PR y comentarios |
| `discovery_interval_seconds` | 300 | Inventario de la organización |
| `release_interval_seconds` | 900 | Releases |
| `reconcile_interval_seconds` | 86400 | Reconciliación completa |
| `max_concurrency` | 1 | Procesa en serie; valores >1 no cambian el comportamiento |
| `sync_issues` | true | Issues |
| `sync_pull_requests` | true | PR nativas |
| `sync_conversation_comments` | true | Comentarios de conversación |
| `sync_labels` | true | Etiquetas `github:*` y de estado |
| `sync_milestones` | true | Milestones por ID |
| `sync_reviews` | false | Archiva revisiones y publica un resumen informativo (nunca aprobaciones) |
| `sync_releases` | false | Metadatos de releases |
| `sync_lfs` / `sync_wiki` / `sync_attachments` | false | No implementado |
| `preserve_local_state` | true | No cambiar estados locales por los remotos |
| `preserve_deleted_source_objects` | true | Conservar lo que desaparezca upstream |
| `max_refs_per_repo` | 500 | Límite de ramas+tags por ciclo |
| `max_api_calls_per_cycle` | 5000 | Máximo de llamadas a GitHub por ejecución; al agotarse, continúa en el ciclo siguiente |
| `http_timeout_seconds` | 30 | Timeout HTTP |

### `[refs]`

Prefijos de los namespaces: `branch_prefix` (`upstream/branches/`),
`pr_prefix` (`upstream/pr/`), `tag_prefix` (`upstream/`) y `archive_prefix`
(`upstream-history/`).

### `[local_names]`

`nombre-en-github = "nombre-en-forgejo"`, para réplicas con otro nombre.

### `[schedule]`

`every`: `daily` (por defecto), `6h`, `hourly`, `15m`, `weekly`, o un intervalo
como `45m` u `8h` (mínimo `5m`). Solo afecta al segundo plano de usuario; se
aplica al cambiarlo desde `gitbridge config`.

### Cuentas y nombres

- La cuenta de GitHub puede ser un usuario o una organización, y se escribe con o
  sin mayúsculas. No tiene que llamarse igual que el destino.
- El destino puede ser el propio usuario del token, pero entonces Forgejo no
  distingue lo que haces tú de lo importado ni te impide editar `upstream/*`. Es
  preferible un usuario aparte para GitBridge y una organización.
- No se crean usuarios: el autor original aparece en la cabecera de cada texto.

### Varias cuentas

Cada configuración replica una cuenta. Para otra, crea un segundo fichero con
`organization`, `state_db`, `git_cache` y `archive_dir` distintos y úsalo con `-c`:

```bash
gitbridge -c ~/.config/gitbridge/otra.toml sync --selected --apply
```

El segundo plano que instala `gitbridge config` atiende a una sola configuración;
programa las demás con tu propio timer o cron.

## 6. Referencia de comandos

Sintaxis general:

```bash
gitbridge [-c CONFIG] [--json] <comando> [opciones]
```

`-c/--config` y `--json` pueden ir antes o después del subcomando. Sin `-c` se
busca como se explica abajo.

### Sin comando, y `config`

`gitbridge` a secas abre el asistente solo si no hay configuración; si la hay,
muestra el estado y termina. `gitbridge config` abre los ajustes. Se busca la
configuración en `$GITBRIDGE_CONFIG`, `/etc/gitbridge/config.toml` y
`~/.config/gitbridge/config.toml`, por ese orden.

### `doctor`

Solo lectura. Comprueba CA/TLS, versión y Swagger de Forgejo (incluidas las rutas
de API necesarias), autenticación, organización, rate limit y scopes del token
GitHub. Sale con código 1 si algo falla.

```bash
gitbridge doctor --json
```

### `discover`

Inventaría los repositorios de la organización GitHub y detecta colisiones con
Forgejo. **No escribe en Forgejo**; solo actualiza el inventario local.

```bash
gitbridge discover
```

Clasifica cada repo: `discovered`, `adoption_candidate`, `blocked_collision`,
`missing_inventory`. Un repo que desaparece del inventario **no** se borra: se
anota y se conserva su mapping.

### `plan --repo REPO`

Muestra qué haría un bootstrap: crear repositorio, adoptar uno existente,
espejar refs, importar metadatos. Cero escrituras en el destino.

```bash
gitbridge plan --repo demo-repo
```

### `bootstrap --repo REPO [--apply]`

Sin `--apply` equivale a `plan`. Con `--apply` (y el repo en la allowlist):

1. crea el repositorio Forgejo normal y privado (o exige adopción si ya existe),
2. desactiva Actions,
3. protege `upstream/branches/*` y `upstream/pr/*` (solo el bot puede escribir),
4. espeja ramas/tags,
5. inicializa **una sola vez** la rama local por defecto,
6. fija esa rama local como default del repositorio,
7. ejecuta la primera sincronización de issues/PR/comentarios.

```bash
gitbridge bootstrap --repo demo-repo --apply
```

### `adopt --repo REPO --confirm-adopt [--make-private] [--accept-webhooks]`

Adopta un repositorio Forgejo existente. Requiere `safety.allow_adoption=true`.
Antes de mapear: revisa push mirrors (bloquea si existen), exige
repositorio privado (o `--make-private`) y hace un backup del estado. No acepta
mirrors ni repos archivados; con webhooks activos exige `--accept-webhooks`.
Desactiva Actions y conserva la rama principal si el repo tiene contenido.

```bash
gitbridge plan --repo demo-repo
gitbridge adopt --repo demo-repo --confirm-adopt --make-private
```

### `sync (--repo REPO | --selected | --all) [--apply] [--force]`

Ciclo incremental. **Sin `--apply` es dry-run**: trabaja sobre una copia
temporal de la base de datos que se descarta, no escribe en Forgejo y no altera
checkpoints persistentes. `--force` ignora los intervalos configurados.
`--selected` usa la selección configurada; `--all` exige `allow_all=true`; `--repo` exige que el repo esté en la allowlist.

```bash
gitbridge sync --repo demo-repo              # simulación
gitbridge sync --repo demo-repo --apply      # ciclo real
gitbridge sync --all --apply                  # solo si allow_all=true
```

### `reconcile --repo REPO [--apply]`

Pasada completa no destructiva: enumera todos los issues, PR y comentarios,
re-sincroniza los mapeados, detecta ausencias remotas (marca `remote_deleted`,
sin borrar), comprueba que los objetos locales existen y detecta ediciones de
comentarios aunque el padre no cambie `updated_at`. Sin `--apply` es dry-run.

```bash
gitbridge reconcile --repo demo-repo --apply
```

### `status [--json]`

Resumen: mapping por repo, checkpoints y lag por stream, conflictos abiertos,
contadores de tablas y últimas ejecuciones. Funciona sin red ni tokens.

### `conflicts [--all]`

Lista conflictos abiertos (o todos). Un conflicto siempre significa que algo
**no** se sobrescribió.

### `resolve-conflict --id N --resolution TEXTO [--accept local|remote] --confirm`

`local` (por defecto) conserva lo que hay en Forgejo y no vuelve a avisar por
esos mismos valores; `remote` deja que el siguiente ciclo escriba el de GitHub.

### `export-report [--output FICHERO]`

JSON de cobertura: objetos por tipo/estado, refs por estado, snapshots,
checkpoints, conflictos y limitaciones. Sin red.

### `backup-state --output FICHERO`

Backup consistente de SQLite (incluye WAL) para recuperación.

## 7. Cómo funciona un ciclo de sincronización

Por cada repositorio mapeado (`service.sync_repo`):

1. **Comprobaciones** (también en `reconcile`): repo local privado, sin Actions y
   sin push mirrors; si no, se bloquea. Se reponen las protecciones que falten.
2. **refs**: `ls-remote` del origen y del destino; por cada rama/tag se hace
   fetch a `refs/cache/...`, se compara SHA y se empuja a `upstream/...` con
   lease si ya existía. Si upstream reescribió historia: snapshot + intento de
   lease; si Forgejo lo bloquea por protección, conflicto.
3. **issues**: se listan desde el watermark (con solape de 180 s), se filtran
   las PR, se crean/actualizan con tres vías. El checkpoint solo avanza si la
   pasada terminó completa.
4. **pulls**: se listan por `updated` descendente. Si el objeto no cambió
   (`updated_at` guardado) se salta. Para cada PR: fetch de
   `refs/pull/N/head` del repo base, verificación de SHA, push a
   `upstream/pr/N`, creación/actualización de la PR nativa y del comentario de
   estado. Las PR ya fusionadas se archivan si no hay PR local, y no se fuerza
   el head si ya existe una (para no auto-cerrarla como fusionada).
5. **comments**: comentarios de conversación; se asocian a la issue/PR local
   mapeada. Si el padre aún no existe se difiere y se reintenta (máximo 5
   intentos; después se archiva el payload y se registra conflicto).
6. **releases** (si está activado): metadatos y JSON; assets no se descargan.
7. **reconcile** si toca: ver §6.

El estado por stream se guarda en `checkpoints` con `watermark`,
`last_attempt_epoch` y datos auxiliares (`deferred_comments`).

## 8. Namespaces de refs

| Ref destino | Origen |
|---|---|
| `refs/heads/upstream/branches/<rama>` | `refs/heads/<rama>` de GitHub |
| `refs/heads/upstream/pr/<n>` | `refs/pull/<n>/head` del repo base |
| `refs/tags/upstream/<tag>` | `refs/tags/<tag>` de GitHub |
| `refs/heads/upstream-history/...` | snapshots antes de una reescritura |

Los nombres se codifican en UTF-8: `[A-Za-z0-9._-]` se conserva y el resto se
escribe `%XX` (incluido `/`). Así `foo` y `foo/bar` no colisionan en el árbol de
refs de Git. La codificación es reversible e inyectiva y se valida con
`git check-ref-format`.

La rama local por defecto (`main` o la original) se inicializa una sola vez y
**nunca** se actualiza desde upstream. Tú trabajas ahí y en tus propias
ramas.

## 9. Mapping, marcadores e idempotencia

Cada objeto importado lleva un marcador determinista en la primera línea:

```
<!-- gitbridge:v1 issue github_issue_id=123 github_repo_id=42 -->
<!-- gitbridge:v1 pr github_pr_id=7 github_repo_id=42 -->
<!-- gitbridge:v1 comment github_comment_id=99 github_repo_id=42 -->
<!-- gitbridge:v1 state github_id=123 github_kind=issue github_repo_id=42 -->
```

El mapping autoritativo está en SQLite por `(gh_repo_id, kind, source_id)`, no en
el marcador. El marcador sirve para recuperarse tras un crash:

1. Antes del POST se registra una intención en `pending_ops`.
2. Tras el crash se busca el marcador en el destino.
3. Si hay **un único** objeto del bot con ese marcador, se adopta.
4. Si hay ambigüedad, el estado queda `indeterminate` y no se reintenta a ciegas.

## 10. Estado remoto, estado local y tres vías

- El estado de GitHub se registra siempre en la base de datos, en la etiqueta
  `github:state:*` y en un comentario informativo gestionado.
- Por defecto **no** se cambia el estado local: si la PR se fusiona en GitHub, la
  PR local sigue como estaba; solo se anota «merged» como estado remoto.
- `title`, `body`, `base` (en PR) y `milestone` se mezclan a tres vías con el
  último valor aplicado por GitBridge:
  - local intacto → se aplica el remoto,
  - local editado y remoto distinto → **conflicto**, se conserva el local,
  - ya iguales → sin cambios.
- Las etiquetas remotas se importan como `github:<nombre>` (truncadas a 50 con
  sufijo `~hash` si hace falta) y se añaden de forma aditiva. Solo se
  reconcilian las de estado. Nunca se eliminan etiquetas locales.

## 11. Conflictos

Tipos habituales (`gitbridge conflicts`):

| kind / field | Significado |
|---|---|
| `issue` / `title`, `body`, `milestone` | Edición local y remota divergentes |
| `pr` / `title`, `body`, `base`, `head_sha` | Ídem en PR |
| `ref` / `refs/heads/...` | Ref gestionada editada localmente o reescritura bloqueada |
| `comment` / `body` | Comentario gestionado editado localmente |
| `remote_deleted` | El objeto ya no existe upstream; copia local preservada |
| `local_missing` | El objeto local mapeado desapareció; no se recrea |
| `repo` / `rename`, `name_collision` | Renombrado/colisión que requiere decisión |

Resolver un conflicto es una decisión humana; `resolve-conflict`
aplica la decisión tomada.

### PR rebasadas

Forgejo rechaza reescribir una rama protegida, así que por defecto una PR rebasada
en GitHub queda como conflicto `protected_rewrite`. Con
`safety.allow_pr_rewrite = true`, GitBridge guarda un snapshot, retira solo la regla
de `upstream/pr/*`, hace el push con lease y restaura la regla. Durante ese instante
otro usuario con escritura podría tocar esas ramas; el lease lo detecta.

## 12. Variables de entorno

| Variable | Uso |
|---|---|
| `GITBRIDGE_CONFIG` | Ruta de configuración por defecto |
| `GITBRIDGE_DEBUG=1` | Propaga tracebacks (desarrollo) |
| `GITBRIDGE_ALLOW_INSECURE_SECRET_PERMS=1` | Solo pruebas: acepta tokens con permisos amplios |

## 13. Códigos de salida

| Código | Significado |
|---|---|
| 0 | Éxito |
| 1 | Algún repositorio falló o está bloqueado, `doctor` con FAIL, o error interno |
| 2 | Error controlado: configuración, seguridad, API, estado… |
| 130 | Interrumpido (Ctrl-C) |
