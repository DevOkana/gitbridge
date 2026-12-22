# GitBridge

[English](README.md) · **Español**

Copia de forma continua tus repositorios de GitHub a tu propio Forgejo, para
trabajar allí sin tocar GitHub. **De GitHub solo lee**. Las pull requests llegan
como **PR nativas de Forgejo**, con su diff, comentarios y etiquetas.

## Empezar

Necesitas Python 3.11+, Git y, para el segundo plano, systemd. No hay más
dependencias.

```bash
git clone https://github.com/<cuenta>/gitbridge.git
cd gitbridge
python3 -m gitbridge
```

La primera vez se abre un asistente que pregunta:

1. **GitHub**: el token y qué cuenta replicar (la tuya, una de tus
   organizaciones u otra). Después, toda la cuenta o solo algunos repositorios.
2. **Forgejo**: dirección, token y dónde guardar las réplicas. Si algún
   repositorio ya existe, decides qué hacer con él.
3. **Periodicidad**: diaria por defecto.
4. **Resumen**: hasta que lo aceptas no se guarda nada.

Al terminar puede quedarse en segundo plano e instala el comando
`~/.local/bin/gitbridge`. El asistente no vuelve a salir:

```bash
gitbridge            # ver el estado
gitbridge config     # cambiar repositorios, periodicidad, tokens o segundo plano
```

### Tokens

| Servicio | Tipo | Permisos |
|---|---|---|
| GitHub | *Fine-grained*, del dueño de los repositorios | **Solo lectura**: Metadata, Contents, Issues, Pull requests |
| Forgejo | De un usuario aparte para GitBridge, a ser posible | Escritura en repositorios, issues y organizaciones; lectura de usuario |

Para una organización, el *Resource owner* del token de GitHub tiene que ser esa
organización, que puede exigir que un administrador lo apruebe. El token solo ve
los repositorios que le des: con «toda la cuenta», elige *All repositories*.

## Ejemplos

**Toda una organización, incluidos los repositorios futuros.** En el paso 1 elige
la organización y «Todo». Cada ciclo busca repositorios nuevos y los crea, siempre
privados. En la configuración equivale a:

```toml
[github]
organization = "mi-organizacion"

[safety]
allow_all = true
auto_create_new_repos = true
```

**Solo algunos repositorios.** Elige «Solo los que yo elija» y escribe números,
rangos o nombres: `1,4-6,mi-repo`.

**La cuenta se llama distinto en cada sitio.** El asistente enseña la relación
(`GitHub/Acme → Forgejo/mi-org`) y pide confirmarla:

```toml
[github]
organization = "Acme"

[forgejo]
organization = "mi-org"      # una organización, o el usuario dueño del token
```

**El repositorio ya existe en Forgejo.** Nunca se toca sin preguntar. Puedes:

- **saltarlo** (por defecto);
- **crear la réplica con otro nombre**, por ejemplo `web-github`;
- **vincularlo**: conserva tus ramas, issues, PR y rama principal, y añade las
  ramas `upstream/*`. Pasa a ser privado y se desactivan sus Actions.

```toml
[safety]
allow_adoption = true
adopt_repos = ["api"]       # vinculado

[local_names]
web = "web-github"          # réplica con otro nombre
```

**Probar sin escribir nada**, o hacer un ciclo a mano:

```bash
gitbridge sync --selected            # simulación
gitbridge sync --selected --apply    # de verdad
gitbridge conflicts                  # lo que no se ha querido sobrescribir
```

## Qué verás en Forgejo

| En GitHub | En Forgejo |
|---|---|
| Rama `main` | `upstream/branches/main`, protegida. Tu `main` local es tuya |
| Tag `v1` | `upstream/v1`, protegido |
| PR 42 | PR nativa desde `upstream/pr/42` (con otro número) |
| Issues, comentarios, etiquetas, milestones | Lo mismo, con enlace y autor original |
| PR cerrada | PR **abierta** con la etiqueta `github:state:closed`: cerrarla es decisión tuya |
| PR ya fusionada antes de importarla | Solo archivo JSON |

Si editas algo importado y también cambia en GitHub, gana lo tuyo y queda un
conflicto anotado.

## Qué no hace

- No escribe en GitHub: la API solo admite `GET`/`HEAD` y Git solo puede hacer
  push a Forgejo.
- No ejecuta workflows, hooks, submódulos ni código importado.
- No fusiona, cierra ni borra nada en Forgejo por cambios en GitHub.
- No copia LFS, wiki, adjuntos ni binarios de releases.
- Una configuración replica una cuenta. Para varias a la vez, consulta
  «Varias cuentas» en el [manual](docs/es/MANUAL.md).

## Documentación

- [Manual](docs/es/MANUAL.md): configuración, comandos y funcionamiento.
- [Operación](docs/es/OPERATIONS.md): servidor, tokens, conflictos, copias y problemas.
- [Registro de cambios](CHANGELOG.es.md)

## Desarrollo

Probado con Forgejo 17.

```bash
python3 -m pytest tests/unit -q          # sin red
FORGEJO_TEST_URL=http://127.0.0.1:33000 FORGEJO_TEST_TOKEN=... \
  python3 -m pytest tests/integration -q  # con un Forgejo desechable
```

## Licencia

[MIT](LICENSE)
