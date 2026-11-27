import logging
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Optional

from engines.registry import LanguageRegistry
from engines.scip.utils import run_with_scroll
from utils.exclusions import DEFAULT_EXCLUDED_DIRS, is_included, load_include_dirs
from utils.helpers import IS_WINDOWS

logger = logging.getLogger(__name__)


def _has_excluded_part(p: Path) -> bool:
    return any(part in DEFAULT_EXCLUDED_DIRS for part in p.parts)


def _run_subprocess(cmd: list, cwd: str, check: bool = False, capture: bool = True) -> subprocess.CompletedProcess:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
        text=True if capture else False,
        shell=IS_WINDOWS,
        check=check,
        creationflags=creationflags,
    )


def _find_arch_dir(start_dir: Path) -> Path:
    """Find the nearest .arch directory traversing upwards."""
    curr = start_dir.resolve()
    while True:
        candidate = curr / ".arch"
        if candidate.is_dir():
            return candidate
        if curr.parent == curr:
            break
        curr = curr.parent
    return start_dir / ".arch"


def _move_index_to_arch(project_dir: Path, language: str, cargo_root: Optional[Path] = None) -> Optional[Path]:
    """Move generated index.scip to .arch/index_{language}.scip."""
    arch_dir = _find_arch_dir(project_dir)
    arch_index = arch_dir / f"index_{language}.scip"
    search_dirs = [project_dir]
    if cargo_root and cargo_root != project_dir:
        search_dirs.append(cargo_root)
    for d in search_dirs:
        index_path = d / "index.scip"
        if index_path.exists():
            arch_index.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(index_path), str(arch_index))
            return arch_index
    if arch_index.exists():
        return arch_index
    return None


def _find_cargo_root(project_dir: Path) -> Path:
    """Find the directory containing Cargo.toml, preferring root, then included subdirectories."""
    if (project_dir / "Cargo.toml").exists():
        return project_dir
    include_dirs = load_include_dirs(project_dir)
    for p in project_dir.rglob("Cargo.toml"):
        if _has_excluded_part(p):
            continue
        if include_dirs is not None:
            rel = str(p.relative_to(project_dir))
            cargo_dir_rel = str(p.parent.relative_to(project_dir)).replace("\\", "/")
            is_parent = any(
                str(Path(inc)).replace("\\", "/").startswith(cargo_dir_rel + "/")
                for inc in include_dirs
            )
            if not is_included(rel, include_dirs) and not is_parent:
                continue
        return p.parent
    return project_dir


def index_rust(project_dir: Path) -> Optional[Path]:
    cargo_root = _find_cargo_root(project_dir)
    logger.info("[SCIP] Indexing Rust project under %s...", cargo_root)
    ra_cmd = ["rust-analyzer", "scip", "."]
    if shutil.which("rustup"):
        ra_cmd = ["rustup", "run", "stable", "rust-analyzer", "scip", "."]

    try:
        rc = run_with_scroll(ra_cmd, cwd=str(cargo_root), shell=IS_WINDOWS)
        if rc != 0:
            raise subprocess.CalledProcessError(rc, "rust-analyzer")
        return _move_index_to_arch(project_dir, "rust", cargo_root)
    except subprocess.CalledProcessError:
        logger.warning("rust-analyzer CLI failed or missing. Attempting to add via rustup...")
        try:
            _run_subprocess(["rustup", "component", "add", "rust-analyzer"], cwd=str(cargo_root), check=True)
            rc = run_with_scroll(["rust-analyzer", "scip", "."], cwd=str(cargo_root), shell=IS_WINDOWS)
            if rc != 0:
                raise subprocess.CalledProcessError(rc, "rust-analyzer")
            return _move_index_to_arch(project_dir, "rust", cargo_root)
        except Exception as err:
            logger.error(
                "Failed to execute rust-analyzer scip: %s. Install via 'rustup component add rust-analyzer'.",
                err,
            )
            return None


def index_dart(project_dir: Path) -> Optional[Path]:
    logger.info("[SCIP] Indexing Dart project under %s...", project_dir)
    if not shutil.which("dart"):
        logger.error("Dart SDK is not on the system PATH.")
        return None

    pubspec_dir = project_dir
    if not (project_dir / "pubspec.yaml").exists():
        pubspecs = [p for p in project_dir.rglob("pubspec.yaml") if not _has_excluded_part(p)]
        if not pubspecs:
            logger.info("[SCIP] No pubspec.yaml found, skipping Dart indexing.")
            return None
        pubspec_dir = pubspecs[0].parent
        logger.info("[SCIP] Using pubspec at %s", pubspec_dir)

    pkg_config = pubspec_dir / ".dart_tool" / "package_config.json"
    pubspec_file = pubspec_dir / "pubspec.yaml"
    is_flutter = False
    if pubspec_file.exists():
        try:
            pubspec_content = pubspec_file.read_text(encoding="utf-8", errors="replace")
            is_flutter = "flutter:" in pubspec_content or "sdk: flutter" in pubspec_content
        except OSError:
            pass

    if not pkg_config.exists():
        try:
            get_cmd = ["flutter", "pub", "get"] if (is_flutter and shutil.which("flutter")) else ["dart", "pub", "get"]
            logger.info("[SCIP] Resolving Dart dependencies with %s...", " ".join(get_cmd))
            _run_subprocess(get_cmd, cwd=str(pubspec_dir), capture=False)
        except Exception:
            logger.debug("Dart pub get failed", exc_info=True)

    is_activated = False
    try:
        res = _run_subprocess(["dart", "pub", "global", "list"], cwd=str(pubspec_dir), capture=True)
        if res.returncode == 0 and res.stdout:
            for line in res.stdout.splitlines():
                parts = line.strip().split()
                if parts and parts[0] == "scip_dart":
                    is_activated = True
                    break
    except Exception:
        pass

    if not is_activated:
        try:
            res = _run_subprocess(["dart", "pub", "global", "activate", "scip_dart"], cwd=str(pubspec_dir), capture=True)
            if res.returncode != 0:
                logger.warning("Failed to activate scip_dart: %s", res.stderr or res.stdout)
        except Exception as e:
            logger.warning("Failed to run dart pub global activate scip_dart: %s", e)

    try:
        rc = run_with_scroll(
            ["dart", "pub", "global", "run", "scip_dart", "."],
            cwd=str(pubspec_dir),
            shell=IS_WINDOWS,
        )
        if rc != 0:
            raise subprocess.CalledProcessError(rc, "scip_dart")
        return _move_index_to_arch(project_dir, "dart", pubspec_dir)
    except subprocess.CalledProcessError as e:
        logger.error("Error executing scip_dart indexer: %s", e)
        return None


def index_python(project_dir: Path) -> Optional[Path]:
    logger.info("[SCIP] Indexing Python project under %s...", project_dir)
    if not shutil.which("scip-python"):
        logger.error("scip-python CLI is not on the system PATH.")
        return None
    try:
        arch_index = project_dir / ".arch" / "index_python.scip"
        arch_index.parent.mkdir(parents=True, exist_ok=True)
        rc = run_with_scroll(
            ["scip-python", "index", "--project-name", str(project_dir.name), "--output", str(arch_index)],
            cwd=str(project_dir),
            shell=IS_WINDOWS,
        )
        if rc != 0:
            raise subprocess.CalledProcessError(rc, "scip-python")
        if arch_index.exists():
            return arch_index
    except subprocess.CalledProcessError as e:
        logger.error("Error executing scip-python: %s", e)
    return None


def index_generic(project_dir: Path, language: str) -> Optional[Path]:
    """Indexer for languages driven by LanguageSpec in LanguageRegistry."""
    spec = LanguageRegistry.get_spec(language)
    if spec and spec.scip_command:
        cmd = list(spec.scip_command)
    else:
        tool_name = spec.scip_binary if spec and spec.scip_binary else f"scip-{language}"
        cmd = [tool_name]
    tool_name = cmd[0]
    logger.info("[SCIP] Indexing %s project under %s...", language.capitalize(), project_dir)
    if not shutil.which(tool_name):
        logger.error("%s CLI is not on the system PATH.", tool_name)
        return None
    try:
        rc = run_with_scroll(cmd, cwd=str(project_dir), shell=IS_WINDOWS)
        if rc != 0:
            raise subprocess.CalledProcessError(rc, tool_name)
        return _move_index_to_arch(project_dir, language)
    except subprocess.CalledProcessError as e:
        logger.error("Error executing %s: %s", tool_name, e)
        return None


def _find_scip_java_jar() -> Optional[Path]:
    """Locate the cached scip-java_2.13-*.jar in Coursier's cache."""
    candidates = []
    if env_cache := os.environ.get("COURSIER_CACHE"):
        candidates.append(Path(env_cache))
    if IS_WINDOWS:
        local_app = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        candidates.append(local_app / "Coursier" / "Cache" / "v1")
    else:
        candidates.append(Path.home() / ".cache" / "coursier" / "v1")
        candidates.append(Path.home() / "Library" / "Caches" / "Coursier" / "v1")

    for cache_dir in candidates:
        if cache_dir.is_dir():
            jars = sorted(cache_dir.rglob("scip-java_2.13-*.jar"), reverse=True)
            if jars:
                return jars[0]
    return None


def _find_gradle_root(project_dir: Path) -> Optional[Path]:
    """Locate the root directory of a Gradle workspace."""
    markers = ("settings.gradle.kts", "settings.gradle", "build.gradle.kts", "build.gradle", "gradlew.bat", "gradlew")
    if any((project_dir / m).exists() for m in markers):
        return project_dir
    return None


def index_kotlin(project_dir: Path) -> Optional[Path]:
    """Index Kotlin/Gradle workspaces (including Android AGP & Kotlin 2.x) via scip-java + semanticdb-kotlinc."""
    scip_java_bin = shutil.which("scip-java")
    if not scip_java_bin:
        logger.error("scip-java CLI is not on the system PATH.")
        return None

    gradle_root = _find_gradle_root(project_dir)
    scip_jar = _find_scip_java_jar()
    if not gradle_root or not scip_jar:
        return index_generic(project_dir, "kotlin")

    gradle_cmd: Optional[str] = None
    if IS_WINDOWS and (gradle_root / "gradlew.bat").exists():
        gradle_cmd = str(gradle_root / "gradlew.bat")
    elif not IS_WINDOWS and (gradle_root / "gradlew").exists():
        gradle_cmd = str(gradle_root / "gradlew")
    else:
        gradle_cmd = shutil.which("gradle")

    if not gradle_cmd:
        return index_generic(project_dir, "kotlin")

    def _fwd(p: Path) -> str:
        return str(p).replace("\\", "/")

    targetroot = gradle_root / "build" / "semanticdb-targetroot"
    targetroot.mkdir(parents=True, exist_ok=True)
    logger.info("[SCIP] Indexing Kotlin Gradle workspace under %s...", gradle_root)

    try:
        with tempfile.TemporaryDirectory(prefix="scip-kotlin-") as tmp:
            tmp_path = Path(tmp)
            with zipfile.ZipFile(scip_jar) as z:
                for jar_name in ("gradle-plugin.jar", "semanticdb-plugin.jar", "semanticdb-agent.jar"):
                    (tmp_path / jar_name).write_bytes(z.read(jar_name))

            init_script = tmp_path / "init-script.gradle"
            init_script.write_text(
                f'''initscript {{
    dependencies {{
        classpath(files("{_fwd(tmp_path / "gradle-plugin.jar")}"))
    }}
}}

import com.sourcegraph.gradle.semanticdb.SemanticdbGradlePlugin

gradle.settingsEvaluated {{ settings ->
    settings.dependencyResolutionManagement {{
        repositoriesMode.set(org.gradle.api.initialization.resolve.RepositoriesMode.PREFER_PROJECT)
    }}
}}

allprojects {{
    repositories {{
        google()
        mavenCentral()
    }}
    project.ext["semanticdbTarget"] = "{_fwd(targetroot)}"
    project.ext["javacPluginJar"] = "{_fwd(tmp_path / "semanticdb-plugin.jar")}"
    project.ext["dependenciesOut"] = "{_fwd(tmp_path / "dependencies.txt")}"
    project.ext["javacAgentPath"] = "{_fwd(tmp_path / "semanticdb-agent.jar")}"
    apply plugin: SemanticdbGradlePlugin
    afterEvaluate {{ p ->
        def scipTask = p.tasks.findByName("scipCompileAll")
        if (scipTask != null) {{
            def kotlincPlugin = p.configurations.detachedConfiguration(
                p.dependencies.create("com.sourcegraph:semanticdb-kotlinc:0.6.0")
            )
            p.tasks.matching {{ it.name == "compileDebugKotlin" || it.name == "compileDebugJavaWithJavac" }}.all {{ t ->
                scipTask.dependsOn(t)
                if (t.name == "compileDebugKotlin") {{
                    t.pluginClasspath.from(kotlincPlugin)
                    t.compilerOptions.freeCompilerArgs.addAll([
                        "-P", "plugin:semanticdb-kotlinc:sourceroot={_fwd(gradle_root)}",
                        "-P", "plugin:semanticdb-kotlinc:targetroot={_fwd(targetroot)}"
                    ])
                }}
            }}
        }}
    }}
}}
''',
                encoding="utf-8",
            )

            gradle_args = [
                gradle_cmd,
                "--no-daemon",
                "--no-configuration-cache",
                "--init-script",
                str(init_script),
                "-Pkotlin.compiler.execution.strategy=in-process",
                f"-Dsemanticdb.targetroot={targetroot}",
                "clean",
                "scipCompileAll",
            ]
            rc = run_with_scroll(gradle_args, cwd=str(gradle_root), shell=IS_WINDOWS)
            if rc != 0:
                raise subprocess.CalledProcessError(rc, gradle_cmd)

            out_scip = gradle_root / "index.scip"
            rc2 = run_with_scroll(
                [scip_java_bin, "index-semanticdb", f"--output={out_scip}", str(targetroot)],
                cwd=str(gradle_root),
                shell=IS_WINDOWS,
            )
            if rc2 != 0:
                raise subprocess.CalledProcessError(rc2, "scip-java")
            return _move_index_to_arch(project_dir, "kotlin", gradle_root)
    except Exception as e:
        logger.error("Error executing Kotlin SCIP indexer: %s", e)
        return None


_INDEXERS = {
    "dart": index_dart,
    "rust": index_rust,
    "python": index_python,
    "kotlin": index_kotlin,
}


def run_indexer(project_dir: Path, language: str) -> Optional[Path]:
    """Executes the appropriate indexer for a language."""
    indexer = _INDEXERS.get(language)
    if indexer:
        return indexer(project_dir)
    return index_generic(project_dir, language)
