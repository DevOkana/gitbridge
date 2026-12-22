# Operación y recuperación

[English](../en/OPERATIONS.md) · **Español**

Guía para desplegar, monitorizar, resolver conflictos y recuperar
GitBridge. Todos los comandos asumen el binario `gitbridge` y
`/etc/gitbridge/config.toml`.

## 1. Prerrequisitos

- Debian/CT con Python 3.11+, Git, SQLite y systemd.
- Acceso de red a `api.github.com`, `github.com` (solo lectura) y a la instancia
  Forgejo (`https://forgejo.example.lan`, por ejemplo).
- CA de tu Forgejo, si es privada, instalada en el sistema o referenciada en `forgejo.ca_file`.
- Usuario de servicio sin privilegios (`gitbridge`).

## 2. Credenciales

### GitHub (solo lectura)

PAT *fine-grained* limitado a la organización/repos autorizados con permisos
**read**:

- Metadata (obligatorio)
- Contents
- Issues
- Pull requests
- Opcional: Checks/Actions (read) solo si se habilitan esas funciones

No usar un PAT clásico con scope `repo` (incluye escritura). El `doctor` falla si
detecta scopes clásicos de escritura. Puede requerir aprobación SSO de la org.

Guardar en un fichero `0600` propiedad del usuario del servicio, p. ej.
`/etc/gitbridge/secrets/github-read-token`
(`sudo install -m 0600 -o gitbridge -g gitbridge token.txt DESTINO`).
GitBridge rechaza ficheros legibles por grupo/otros.

### Forgejo

Token de un usuario bot con permisos sobre la organización destino. Guardar en
`/etc/gitbridge/secrets/forgejo-token` (0600). El bot debe poder:

- crear/editar repositorios en la organización,
- gestionar issues/PR/comentarios/labels/milestones,
- configurar protecciones de rama,
- hacer push Git en el namespace `upstream/*`.

Las demás personas y herramientas usan **sus propias** cuentas, nunca el token del bot.

## 3. Instalación

```bash
# Simulación (por defecto, no toca nada):
deploy/install.sh --dry-run

# Instalación real (no arranca ni habilita servicios):
sudo deploy/install.sh --apply
```

El instalador:

- crea el usuario de sistema `gitbridge` (solo con `--apply`),
- copia el paquete a `/opt/gitbridge` y un wrapper en `/usr/local/bin`,
- instala los units en `/etc/systemd/system` (con backup si difieren),
- crea `/etc/gitbridge/secrets` con 0750 si no existe,
- **nunca** sobrescribe una configuración existente,
- **no** habilita ni arranca servicios, ni reinicia nada.

Copiar la configuración de ejemplo y editarla:

```bash
sudo install -d -m 0755 /etc/gitbridge
sudo cp config.example.toml /etc/gitbridge/config.toml
sudo editor /etc/gitbridge/config.toml
```

Claves importantes de seguridad:

- `[safety] allow_remote_writes` debe ser `false` (un `true` se rechaza al
  cargar la configuración).
- `allow_all=false` y `repo_allowlist` con un solo repositorio al empezar.
- `auto_create_new_repos=false` y `allow_adoption=false` hasta autorización.
- `require_private_destination=true`.

## 4. Comprobación previa

```bash
gitbridge doctor -c /etc/gitbridge/config.toml
```

Solo lectura: DNS/TLS/CA, versión y Swagger de Forgejo, usuario y organización,
permisos del token GitHub y rate limit. La salida está saneada. El exit code es
distinto de cero si algo falla.

## 5. Descubrimiento y plan

```bash
gitbridge discover -c /etc/gitbridge/config.toml --json
gitbridge plan --repo demo-repo -c /etc/gitbridge/config.toml
```

`discover` inventaría la organización GitHub y detecta colisiones con Forgejo
sin escribir en el destino. `plan` no escribe nada y muestra qué se haría.

## 6. Primer repositorio

```bash
# 1. Simular el ciclo completo (por defecto ya es dry-run):
gitbridge sync --repo demo-repo -c /etc/gitbridge/config.toml

# 2. Crear el repo Forgejo normal/privado, proteger el namespace,
#    espejar refs e inicializar la rama local una sola vez:
gitbridge bootstrap --repo demo-repo --apply -c /etc/gitbridge/config.toml

# 3. Ciclo real:
gitbridge sync --repo demo-repo --apply -c /etc/gitbridge/config.toml
```

`bootstrap` exige que el repo esté en la allowlist (o `allow_all=true`).
Si el repositorio ya existe en Forgejo, se niega salvo adopción explícita:

```bash
gitbridge plan --repo demo-repo          # muestra push mirrors/webhooks/visibilidad
gitbridge adopt --repo demo-repo --confirm-adopt \
  --make-private --accept-webhooks -c /etc/gitbridge/config.toml
```

`adopt` requiere `safety.allow_adoption=true`, se niega si hay push mirrors, exige
revisar los webhooks activos (`--accept-webhooks`), exige un repo privado y hace un backup del estado
antes de mapear.

Verificación:

```bash
gitbridge status --json
gitbridge conflicts
# En Forgejo: abrir la PR importada, revisarla y volver a sincronizar.
```

## 7. Servicio systemd

```bash
sudo touch /etc/gitbridge/AUTHORIZED      # sin este fichero no arranca
sudo systemctl daemon-reload
sudo systemctl start gitbridge.service   # una iteración manual
sudo systemctl enable --now gitbridge.timer
journalctl -u gitbridge.service -f
```

El timer ejecuta un ciclo cada ~120 s con solapamiento cero (lock exclusivo).
El servicio ejecuta `sync --selected`: solo la allowlist, salvo `allow_all=true`.
Si algo falla termina con código 1 y systemd lo marca como `failed`.
El servicio es `oneshot`; los intervalos por recurso (Git/PR/issues 120 s,
releases 900 s, reconciliación 86400 s) se aplican dentro del ciclo.

## 8. Monitorización

```bash
gitbridge status --json
gitbridge export-report --output /tmp/gitbridge-report.json
```

`status` muestra mapping, checkpoints, lag por stream y conflictos abiertos.
`export-report` incluye cobertura por tipo/estado, snapshots y limitaciones.
Los logs son JSON por línea en stderr → journald, siempre saneados.

Señales de alarma:

- `mapping_state` bloqueado o `last_error` persistente,
- lag creciente en un stream,
- conflictos nuevos,
- push mirror o webhook inesperado en el repo destino (bloquea el sync).

## 9. Conflictos

```bash
gitbridge conflicts
gitbridge resolve-conflict --id 12 --resolution "lo dejo así" --confirm          # conserva lo local
gitbridge resolve-conflict --id 13 --resolution "vale GitHub" --accept remote --confirm
```

Un conflicto significa que GitBridge *no* sobrescribió algo: una edición local
divergente, una ref editada, un force-push bloqueado, un objeto remoto borrado…
Resolverlo exige una decisión humana. `--accept remote` vale para título, cuerpo,
base, milestone y comentarios: el siguiente ciclo escribe el valor de GitHub, salvo
que lo local haya vuelto a cambiar. Los fallos pasajeros se cierran solos.

Las PR rebasadas en GitHub son muy habituales: con `safety.allow_pr_rewrite=true`
se actualizan solas (ver «PR rebasadas» en el manual). En los demás casos de `protected_rewrite`:

1. Revisar el snapshot en `upstream-history/...` y el SHA remoto.
2. Con autorización, retirar temporalmente la protección o renombrar la rama en
   Forgejo.
3. `gitbridge sync --repo X --apply --force`.
4. Restaurar la protección.

Nunca se ejecutan merges automáticos.

## 10. Backup y restauración

```bash
# Backup consistente (API de backup de SQLite, incluye WAL):
gitbridge backup-state --output /var/backups/gitbridge/state-$(date +%F).sqlite3
```

Backup recomendado: diario del estado, más el `archive_dir` y el `git_cache`
(o al menos el estado; el cache se puede reconstruir desde GitHub).

Restauración en entorno aislado:

1. Detener el timer: `sudo systemctl stop gitbridge.timer`.
2. Copiar el backup a `storage.state_db` (con el servicio parado).
3. `gitbridge status` para verificar mappings y checkpoints.
4. `gitbridge sync --repo X` (dry-run) y después `--apply`.
5. Arrancar el timer.

Si el estado se pierde pero los repos Forgejo existen, **no** ejecutar
`bootstrap` a ciegas: usar `discover` y `adopt` tras confirmar que no hay
duplicados.

## 11. Rollback

```bash
sudo systemctl stop gitbridge.timer
gitbridge backup-state --output /var/backups/gitbridge/pre-rollback.sqlite3
# Restaurar el estado anterior si hace falta (ver §10).
```

El rollback **no borra** repositorios locales: se dejan intactos para revisión.
Para desinstalar, deshabilitar el timer y retirar los units; no se tocan los
datos de `/var/lib/gitbridge`.

## 12. Rotación de token

1. Crear el nuevo token (mismos permisos de lectura / bot).
2. Escribir el fichero nuevo con 0600 (fichero temporal y `mv` atómico).
3. `gitbridge doctor` y `gitbridge sync --repo X` (dry-run).
4. Revocar el token antiguo.

No se requieren reinicios si el fichero se lee en cada ejecución.

En una instalación de usuario basta `gitbridge config` → «Cambiar token…»: lo
comprueba antes de guardarlo.

### Problemas frecuentes

| Mensaje o síntoma | Qué hacer |
|---|---|
| `github API error 401` | El token ha caducado o se ha revocado: cámbialo |
| Faltan repositorios | El token no los ve: revisa *Repository access* y, en una organización, su aprobación |
| `ya existe un repositorio con ese nombre` | `gitbridge config` → «Cambiar repositorios» y decide qué hacer |
| `Actions are enabled on destination` | Desactiva Actions en ese repositorio de Forgejo |
| `push mirror detected` | Quita el push mirror: publicaría fuera lo importado |
| `API budget exhausted` | Normal en una primera copia grande: el ciclo siguiente continúa |
| `another GitBridge process holds the state lock` | Ya hay un ciclo en marcha |
| `$DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined` | Corregido en 0.1.1. En 0.1.0, ejecuta antes `export XDG_RUNTIME_DIR=/run/user/$(id -u)` |
| `tu usuario no tiene una sesión de systemd` | `sudo loginctl enable-linger $USER` y repite `gitbridge config` |
| Deja de sincronizar al cerrar sesión | `loginctl enable-linger $USER` |

Registro del segundo plano: `journalctl --user -u gitbridge.service` (sin `--user` si lo
configuraste como root, que usa un servicio del sistema).

## 13. Limitaciones operativas conocidas

- Force-push upstream sobre ramas protegidas no actualiza el espejo (conflicto +
  snapshot), salvo en PR con `allow_pr_rewrite`.
- Revisiones inline se archivan, no se recrean línea a línea.
- Assets de releases, LFS, wiki y adjuntos no se descargan por defecto.
- Una desaparición del inventario GitHub puede ser pérdida de permisos: nunca se
  borra nada local.
