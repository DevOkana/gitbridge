# Registro de cambios

[English](CHANGELOG.md) · **Español**

Las versiones siguen [SemVer 2.0.0](https://semver.org/lang/es/). Mientras la versión
sea `0.y.z`, los comandos y la configuración pueden cambiar entre versiones menores.

## [0.1.0] - 2026-12-22

Primera versión utilizable.

### Añadido

- Réplica continua en un solo sentido, de GitHub a Forgejo. De GitHub solo se lee.
- PR nativas de Forgejo, también desde forks, con diff, comentarios, etiquetas y milestones.
- Asistente, estado y ajustes desde el comando `gitbridge`.
- Toda la cuenta u organización, incluidos los repositorios futuros, o solo los elegidos.
- Nombres distintos de cuenta y repositorio en cada lado.
- Repositorios que ya existen en Forgejo: saltar, replicar con otro nombre o vincular.
- Sincronización en segundo plano con systemd: diaria por defecto, configurable.
- Mezcla a tres vías y registro de conflictos: el trabajo local no se sobrescribe.
- Ramas y tags gestionados protegidos, y snapshots antes de una reescritura.
- `doctor`, `plan`, `reconcile`, `export-report` y `backup-state`.
- Documentación en inglés y español.

### Limitaciones conocidas

- No se copian LFS, wikis, adjuntos ni binarios de releases.
- Las PR cerradas en GitHub siguen abiertas en Forgejo, con `github:state:closed`.
- Probado con Forgejo 17 y una cuenta personal de GitHub; las organizaciones solo se
  han probado con un GitHub simulado.
