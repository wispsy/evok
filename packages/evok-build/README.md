# Evok Build

Evok Build is a Python build backend with an importable build plan. It creates
pure-Python wheels and source distributions through standard PEP 517 frontends.

```toml
[build-system]
requires = ["evok-build>=0.1.0,<0.2.0"]
build-backend = "evok_build.backend"
```

```python
from evok_build import Builder, Project

builder = Builder(Project.load("."))
plan = builder.plan("wheel")
for entry in plan.files:
    print(entry.archive_path, entry.reason)
artifact = builder.execute(plan)
print(artifact.path, artifact.sha256)
```

The first backend supports static project metadata, package discovery, package
data, console and GUI scripts, and reproducible archive metadata. Use
`[tool.evok-build]` to set `module-root`, `module-name`, `source-include`,
`source-exclude`, or `wheel-exclude`. Module names can be dotted and multiple
roots can be listed. Existing `[tool.uv.build-backend]` settings for these
options also work. Editable installations, broad namespace discovery, and the
remaining backend compatibility cases are tracked separately.
