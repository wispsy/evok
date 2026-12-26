import hashlib
import io
import json
from urllib.error import HTTPError

import pytest
from evok_build import Builder


class WheelIndex:
    url = "https://index.example.test/simple/"

    def __init__(self, root):
        self.root = root
        self.files = {}
        self.responses = {}
        self.requests = []

    def add(
        self, name, version, dependencies=(), *, sidecar=True, extras=None,
        module_source=None, scripts=None, **attributes,
    ):
        module = name.replace("-", "_")
        project = self.root / f"{name}-{version}"
        source = project / "src" / module
        source.mkdir(parents=True)
        (source / "__init__.py").write_text(
            module_source or "def main():\n    print('installed from a wheel')\n", encoding="utf-8"
        )
        (project / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "{version}"\n'
            f"dependencies = {json.dumps(dependencies)}\n"
            f'[project.scripts]\n{name} = "{module}:main"\n'
        )
        if extras:
            with (project / "pyproject.toml").open("a") as config:
                config.write("\n[project.optional-dependencies]\n")
                for extra, extra_dependencies in extras.items():
                    config.write(f"{extra} = {json.dumps(extra_dependencies)}\n")
        if scripts:
            script_directory = project / "scripts"
            script_directory.mkdir()
            for command, content in scripts.items():
                (script_directory / command).write_text(content, encoding="utf-8")
            with (project / "pyproject.toml").open("a") as config:
                config.write('\n[tool.evok-build]\ndata = { scripts = "scripts" }\n')
        builder = Builder(project)
        artifact = builder.execute(builder.plan("wheel"), self.root / "wheels")
        return self.offer(
            name, artifact.path.name, artifact.path.read_bytes(), sidecar, **attributes
        )

    def offer(self, name, filename, content, sidecar=True, **attributes):
        url = "https://files.example.test/" + filename
        record = {"filename": filename, "url": url, "hashes": {"sha256": self.digest(content)}}
        if sidecar:
            from evok.index import _wheel_metadata

            metadata = _wheel_metadata(content)
            self.responses[url + ".metadata"] = metadata
            record["core-metadata"] = {"sha256": self.digest(metadata)}
        self.responses[url] = content
        self.files.setdefault(name, []).append(record | attributes)
        return url

    @staticmethod
    def digest(content):
        return hashlib.sha256(content).hexdigest()

    def open(self, request, timeout):
        url = request.full_url
        self.requests.append(url)
        if url in self.responses:
            return io.BytesIO(self.responses[url])
        if url.startswith(self.url):
            assert request.get_header("Accept").split(", ")[0] == "application/vnd.pypi.simple.v1+json"
            name = url.removeprefix(self.url).rstrip("/")
            if name in self.files:
                return io.BytesIO(json.dumps({"files": self.files[name]}).encode())
        raise HTTPError(url, 404, "Not Found", {}, None)


@pytest.fixture
def wheel_index(tmp_path, monkeypatch):
    from evok.metadata import PyPISimpleClient

    monkeypatch.setenv("EVOK_CACHE_DIR", str(tmp_path / "artifact-cache"))
    index = WheelIndex(tmp_path / "fixture-index")
    original_init = PyPISimpleClient.__init__

    def init(self, index_url="https://pypi.org/simple/"):
        original_init(self, index_url)
        self._opener.open = index.open

    monkeypatch.setattr(PyPISimpleClient, "__init__", init)
    return index
