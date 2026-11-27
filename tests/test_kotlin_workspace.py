from pathlib import Path

from db import DbConnection, Repository
from engines.registry import LanguageRegistry
from engines.scip.indexers import index_kotlin
from engines.scip.wrapper import detect_languages
from engines.treesitter import sync_project_to_db
from engines.treesitter.annotations import extract_annotations
from engines.treesitter.extractor import extract_symbols_from_file
from engines.treesitter.folding import fold_code
from engines.treesitter.loader import get_parser, load_language
from engines.treesitter.types_extractor import extract_types
from utils.exclusions import DEFAULT_EXCLUDED_DIRS


def test_kotlin_registered_in_language_registry():
    spec = LanguageRegistry.get_spec("kotlin")
    assert spec is not None
    assert spec.extensions == (".kt", ".kts")
    assert "build.gradle.kts" in spec.manifest_names
    assert "settings.gradle.kts" in spec.manifest_names
    assert LanguageRegistry.detect_language("Main.kt") == "kotlin"
    assert LanguageRegistry.detect_language("build.gradle.kts") == "kotlin"
    assert LanguageRegistry.detect_language_from_name("build.gradle.kts") == "kotlin"
    assert LanguageRegistry.detect_language_from_name("settings.gradle.kts") == "kotlin"
    assert load_language("kotlin") is not None


def test_kotlin_workspace_detection_and_exclusions(tmp_path: Path):
    (tmp_path / "settings.gradle.kts").write_text('rootProject.name = "demo"\ninclude(":app", ":core")\n', encoding="utf-8")
    (tmp_path / "build.gradle.kts").write_text("plugins { kotlin(\"jvm\") }\n", encoding="utf-8")

    # Build/cache dirs that must be excluded
    assert ".gradle" in DEFAULT_EXCLUDED_DIRS
    assert ".kotlin" in DEFAULT_EXCLUDED_DIRS
    assert "build" in DEFAULT_EXCLUDED_DIRS

    app_src = tmp_path / "app" / "src" / "main" / "kotlin" / "com" / "example"
    app_src.mkdir(parents=True)
    (app_src / "App.kt").write_text("package com.example\nfun main() {}\n", encoding="utf-8")

    core_src = tmp_path / "core" / "src" / "main" / "kotlin" / "com" / "example"
    core_src.mkdir(parents=True)
    (core_src / "Model.kt").write_text("package com.example\ndata class Item(val id: String)\n", encoding="utf-8")

    # Excluded build artifacts should not be synced
    build_dir = tmp_path / "app" / "build" / "generated"
    build_dir.mkdir(parents=True)
    (build_dir / "Generated.kt").write_text("class Generated\n", encoding="utf-8")

    gradle_dir = tmp_path / ".gradle" / "cache"
    gradle_dir.mkdir(parents=True)
    (gradle_dir / "Cached.kts").write_text("val cached = 1\n", encoding="utf-8")

    detected = detect_languages(tmp_path)
    assert "kotlin" in detected

    db_dir = tmp_path / ".arch"
    db_dir.mkdir()
    db_conn = DbConnection(db_dir / "arch.db")
    repo = Repository(db_conn)
    try:
        total = sync_project_to_db(repo, tmp_path, languages=["kotlin"])
        assert total >= 2
        files = {row["filepath"] for row in repo.graph.get_all_symbols()}
        assert "app/src/main/kotlin/com/example/App.kt" in files
        assert "core/src/main/kotlin/com/example/Model.kt" in files
        assert not any("build/" in f or ".gradle/" in f for f in files)
    finally:
        db_conn.close()


def test_kotlin_symbol_extraction(tmp_path: Path):
    kt_file = tmp_path / "Sample.kt"
    kt_file.write_text(
        """package com.example.app

@Entity
class User(val name: String) {
    companion object {
        fun create(): User = User("a")
    }
    fun greet() {
        println(name)
    }
    constructor(age: Int) : this(age.toString())
}

interface Repo {
    fun findAll(): List<User>
}

object Singleton {
    val x = 1
}

enum class Role { ADMIN, USER }
typealias UserId = String
fun topLevel(a: Int): Int = a + 1
""",
        encoding="utf-8",
    )

    syms = extract_symbols_from_file(kt_file, project_root=tmp_path)
    by_sym = {s.symbol: s for s in syms}

    assert by_sym["Sample.kt::User"].kind == "Class"
    assert by_sym["Sample.kt::User::Companion"].kind == "Object"
    assert by_sym["Sample.kt::User::Companion"].parent_symbol == "Sample.kt::User"
    assert by_sym["Sample.kt::User::Companion::create"].kind == "Method"
    assert by_sym["Sample.kt::User::Companion::create"].parent_symbol == "Sample.kt::User::Companion"
    assert by_sym["Sample.kt::User::greet"].kind == "Method"
    assert by_sym["Sample.kt::User::greet"].parent_symbol == "Sample.kt::User"
    assert by_sym["Sample.kt::User::constructor"].kind == "Constructor"
    assert by_sym["Sample.kt::User::constructor"].parent_symbol == "Sample.kt::User"
    assert by_sym["Sample.kt::Repo"].kind == "Interface"
    assert by_sym["Sample.kt::Repo::findAll"].kind == "Method"
    assert by_sym["Sample.kt::Singleton"].kind == "Object"
    assert by_sym["Sample.kt::Role"].kind == "Enum"
    assert by_sym["Sample.kt::UserId"].kind == "TypeAlias"
    assert by_sym["Sample.kt::topLevel"].kind == "Function"


def test_kotlin_annotations_types_and_folding():
    code = b"""@Service
private suspend fun fetch(id: String): User {
    return repo.get(id)
}
"""
    parser = get_parser("kotlin")
    assert parser is not None
    root = parser.parse(code).root_node
    fn = next(c for c in root.children if c.type == "function_declaration")

    ann = extract_annotations(fn, code, "kotlin")
    assert ann["decorators"] == ["@Service"]
    assert ann["visibility"] == "private"
    assert ann["is_async"] is True

    typ = extract_types(fn, code, "kotlin")
    assert typ["parameters"] == [{"name": "id", "type": "String", "default": None}]
    assert typ["return_type"] == "User"

    folded = fold_code(code, "kotlin")
    assert "private suspend fun fetch(id: String): User" in folded
    assert "..." in folded
    assert "repo.get(id)" not in folded


def test_index_kotlin_gradle_init_script_uses_forward_slashes(tmp_path: Path, monkeypatch):
    import zipfile
    from unittest.mock import patch

    (tmp_path / "settings.gradle.kts").write_text('rootProject.name = "demo"\n', encoding="utf-8")
    (tmp_path / "gradlew.bat").write_text("@echo off\n", encoding="utf-8")
    (tmp_path / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / ".arch").mkdir()

    fake_jar = tmp_path / "scip-java_2.13-0.12.3.jar"
    with zipfile.ZipFile(fake_jar, "w") as z:
        for name in ("gradle-plugin.jar", "semanticdb-plugin.jar", "semanticdb-agent.jar"):
            z.writestr(name, b"dummy")

    captured_init_scripts = []

    def fake_run_with_scroll(cmd, cwd=None, shell=False):
        if "--init-script" in cmd:
            init_path = Path(cmd[cmd.index("--init-script") + 1])
            captured_init_scripts.append(init_path.read_text(encoding="utf-8"))
        elif "index-semanticdb" in cmd:
            (Path(cwd) / "index.scip").write_bytes(b"SCIP_DATA")
        return 0

    with (
        patch("engines.scip.indexers.shutil.which", return_value="C:/bin/scip-java.bat"),
        patch("engines.scip.indexers._find_scip_java_jar", return_value=fake_jar),
        patch("engines.scip.indexers.run_with_scroll", side_effect=fake_run_with_scroll),
    ):
        result = index_kotlin(tmp_path)

    assert result == tmp_path / ".arch" / "index_kotlin.scip"
    assert result.read_bytes() == b"SCIP_DATA"
    assert len(captured_init_scripts) == 1
    script = captured_init_scripts[0]
    assert "semanticdb-kotlinc:0.6.0" in script
    assert "RepositoriesMode.PREFER_PROJECT" in script
    assert 'classpath(files("' in script
    assert "\\" not in script.split("classpath(files(\"")[1].split("\"))")[0]

