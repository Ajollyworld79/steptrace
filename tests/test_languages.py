"""bisect on small real projects in many languages, with each language's own test tools.

Not part of the default run: it needs the toolchains and downloads packages.

    uv run pytest -m languages            # skips what is not installed
    STEPTRACE_ALL_LANGUAGES=1 uv run pytest -m languages    # CI: a missing tool fails
"""

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from steptrace import demo
from steptrace.bisect import BisectInput, _bisect, failing_tests
from steptrace.operations import no_progress
from steptrace.store import DEMO_SESSION
from steptrace.test_commands import TestsInput as SuggestInput
from steptrace.test_commands import _tests
from tests.gitutil import make_repo

pytestmark = [pytest.mark.languages, pytest.mark.build_cache]


@dataclass(frozen=True)
class Project:
    tool: str
    test: str
    source: str
    """The file the agent edits; it holds `v0` and `a + b`."""
    files: dict[str, str]
    setup: str | None = None
    names_failures: bool = True


C_LIKE = "// v0\n"
JUNIT_TEST = (
    "import org.junit.jupiter.api.*;\nclass CalcTest {\n"
    "  @Test void adds() { Assertions.assertEquals(5, Calc.add(2, 3)); }\n}\n"
)

PROJECTS = {
    "c-make": Project(
        "cc", "make test", "calc.c",
        {
            "calc.c": C_LIKE + "int add(int a, int b) { return a + b; }\n",
            "main.c": "int add(int, int);\nint main(void) { return add(2, 3) == 5 ? 0 : 1; }\n",
            "Makefile": "app: calc.o main.o\n\tcc -o app calc.o main.o\n"
            ".PHONY: test\ntest: app\n\t./app\n",
        },
        names_failures=False,
    ),
    "cargo": Project(
        "cargo", "cargo test", "src/lib.rs",
        {
            "Cargo.toml": '[package]\nname = "calc"\nversion = "0.1.0"\nedition = "2021"\n',
            ".gitignore": "target\n",
            "src/lib.rs": C_LIKE + "pub fn add(a: i32, b: i32) -> i32 { a + b }\n"
            "#[test]\nfn adds() { assert_eq!(add(2, 3), 5); }\n",
        },
    ),
    "dotnet": Project(
        "dotnet", "dotnet test", "Calc.cs",
        {
            "Calc.csproj": '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
            "<TargetFramework>net@DOTNET@.0</TargetFramework></PropertyGroup><ItemGroup>"
            '<PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.11.1" />'
            '<PackageReference Include="xunit" Version="2.9.2" />'
            '<PackageReference Include="xunit.runner.visualstudio" Version="2.8.2" />'
            "</ItemGroup></Project>\n",
            ".gitignore": "bin\nobj\n",
            "Calc.cs": C_LIKE
            + "public static class Calc { public static int Add(int a, int b) => a + b; }\n",
            "CalcTest.cs": "public class CalcTest {\n"
            "  [Xunit.Fact] public void Adds() => Xunit.Assert.Equal(5, Calc.Add(2, 3));\n}\n",
        },
    ),
    "go": Project(
        "go", "go test ./...", "calc.go",
        {
            "go.mod": "module calc\n\ngo 1.21\n",
            "calc.go": C_LIKE + "package calc\n\nfunc Add(a, b int) int { return a + b }\n",
            "calc_test.go": 'package calc\n\nimport "testing"\n\n'
            'func TestAdd(t *testing.T) {\n\tif Add(2, 3) != 5 {\n\t\tt.Fatal("add")\n\t}\n}\n',
        },
    ),
    "gradle": Project(
        "gradle", "gradle test", "src/main/java/Calc.java",
        {
            "build.gradle": "plugins { id 'java' }\nrepositories { mavenCentral() }\n"
            "dependencies {\n  testImplementation 'org.junit.jupiter:junit-jupiter:5.11.4'\n"
            "  testRuntimeOnly 'org.junit.platform:junit-platform-launcher'\n}\n"
            "test { useJUnitPlatform() }\n",
            "settings.gradle": "rootProject.name = 'calc'\n",
            ".gitignore": "build\n.gradle\n",
            "src/main/java/Calc.java": C_LIKE
            + "class Calc { static int add(int a, int b) { return a + b; } }\n",
            "src/test/java/CalcTest.java": JUNIT_TEST,
        },
    ),
    "maven": Project(
        "mvn", "mvn test", "src/main/java/Calc.java",
        {
            "pom.xml": '<project xmlns="http://maven.apache.org/POM/4.0.0">'
            "<modelVersion>4.0.0</modelVersion>"
            "<groupId>x</groupId><artifactId>calc</artifactId><version>1</version>"
            "<properties><maven.compiler.release>17</maven.compiler.release>"
            "<project.build.sourceEncoding>UTF-8</project.build.sourceEncoding></properties>"
            "<dependencies><dependency><groupId>org.junit.jupiter</groupId>"
            "<artifactId>junit-jupiter</artifactId><version>5.11.4</version>"
            "<scope>test</scope></dependency></dependencies>"
            "<build><plugins><plugin><artifactId>maven-surefire-plugin</artifactId>"
            "<version>3.5.2</version></plugin></plugins></build></project>\n",
            ".gitignore": "target\n",
            "src/main/java/Calc.java": C_LIKE
            + "class Calc { static int add(int a, int b) { return a + b; } }\n",
            "src/test/java/CalcTest.java": JUNIT_TEST,
        },
    ),
    "node": Project(
        "node", "npm test", "calc.js",
        {
            "package.json": '{"scripts": {"test": "node --test"}}\n',
            "calc.js": C_LIKE + "exports.add = (a, b) => a + b;\n",
            "calc.test.js": "const test = require('node:test'), assert = require('node:assert');\n"
            "test('adds', () => assert.equal(require('./calc.js').add(2, 3), 5));\n",
        },
    ),
    "phpunit": Project(
        "composer", "vendor/bin/phpunit", "src/Calc.php",
        {
            "composer.json": '{"require-dev": {"phpunit/phpunit": "^10 || ^11 || ^12"},'
            ' "autoload": {"classmap": ["src"]}}\n',
            ".gitignore": "vendor\ncomposer.lock\n.phpunit.cache\n",
            "phpunit.xml": '<phpunit bootstrap="vendor/autoload.php"><testsuites>'
            '<testsuite name="all"><directory>tests</directory></testsuite>'
            "</testsuites></phpunit>\n",
            "src/Calc.php": "<?php // v0\n"
            "class Calc { static function add(int $a, int $b): int { return $a + $b; } }\n",
            "tests/CalcTest.php": "<?php\nclass CalcTest extends PHPUnit\\Framework\\TestCase {\n"
            "  function testAdds(): void { $this->assertSame(5, Calc::add(2, 3)); }\n}\n",
        },
        setup="composer install --quiet --no-interaction",
    ),
    "rspec": Project(
        "bundle", "bundle exec rspec", "calc.rb",
        {
            "Gemfile": 'source "https://rubygems.org"\ngem "rspec"\n',
            ".rspec": "--require ./calc\n",
            ".gitignore": "vendor\n.bundle\nGemfile.lock\n",
            "calc.rb": "# v0\ndef add(a, b)\n  a + b\nend\n",
            "spec/calc_spec.rb": 'RSpec.describe "Calc" do\n'
            '  it("adds") { expect(add(2, 3)).to eq 5 }\nend\n',
        },
        setup="bundle install --quiet",
    ),
    "swift": Project(
        "swift", "swift test", "Sources/Calc/Calc.swift",
        {
            "Package.swift": "// swift-tools-version:5.7\nimport PackageDescription\n"
            'let package = Package(name: "Calc", targets: [\n'
            '  .target(name: "Calc"), .testTarget(name: "CalcTests", dependencies: ["Calc"])])\n',
            ".gitignore": ".build\n",
            "Sources/Calc/Calc.swift": C_LIKE
            + "public func add(_ a: Int, _ b: Int) -> Int { return a + b }\n",
            "Tests/CalcTests/CalcTests.swift": "import XCTest\n@testable import Calc\n"
            "final class CalcTests: XCTestCase {\n"
            "  func testAdds() { XCTAssertEqual(add(2, 3), 5) }\n}\n",
        },
    ),
    "typescript": Project(
        "npm", "npm test", "src/calc.ts",
        {
            "package.json": '{"type": "module",'
            ' "scripts": {"test": "tsc && node --test dist/*.js"},'
            ' "devDependencies": {"typescript": "^5", "@types/node": "^22"}}\n',
            ".gitignore": "node_modules\ndist\npackage-lock.json\n",
            "tsconfig.json": '{"compilerOptions": {"target": "es2022", "module": "nodenext",'
            ' "outDir": "dist", "rootDir": "src", "strict": true, "incremental": true,'
            ' "types": ["node"]}, "include": ["src"]}\n',
            "src/calc.ts": C_LIKE
            + "export const add = (a: number, b: number): number => a + b;\n",
            "src/calc.test.ts": "import test from 'node:test';\nimport assert from 'node:assert';\n"
            "import { add } from './calc.js';\ntest('adds', () => assert.equal(add(2, 3), 5));\n",
        },
        setup="npm install --silent --no-audit --no-fund",
    ),
}  # fmt: skip


def _installed(tool: str) -> bool:
    if tool == "swift" and sys.platform == "darwin":  # Apple ships XCTest only with Xcode
        return subprocess.run(["xcrun", "--find", "xctest"], capture_output=True).returncode == 0
    return shutil.which(tool) is not None


def _dotnet_major() -> str:
    version = subprocess.run(["dotnet", "--version"], capture_output=True, text=True, check=True)
    return version.stdout.split(".")[0]


@pytest.mark.parametrize("name", PROJECTS)
def test_bisect_finds_the_bug(env: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    project = PROJECTS[name]
    if not _installed(project.tool):
        if os.environ.get("STEPTRACE_ALL_LANGUAGES"):
            pytest.fail(f"{project.tool} is not installed")
        pytest.skip(f"{project.tool} is not installed")
    files = dict(project.files)
    if name == "dotnet":
        files["Calc.csproj"] = files["Calc.csproj"].replace("@DOTNET@", _dotnet_major())
    monkeypatch.setenv("BUNDLE_PATH", "vendor/bundle")  # not the machine's gems
    repo = env / "calc"
    make_repo(repo, files)

    monkeypatch.setattr(demo, "BASE_FILES", files)
    recorder = demo._Recorder(repo)
    recorder.user("Tidy up the calculator")
    recorder.edit(project.source, "v0", "v1")
    recorder.edit(project.source, "v1", "v2")
    # The same size as before, so a build cache that is fooled by that shows up.
    plus, minus = ("$a + $b", "$a - $b") if name == "phpunit" else ("a + b", "a - b")
    recorder.edit(project.source, plus, minus)
    bug = recorder.steps - 1
    recorder.edit(project.source, "v2", "v3")
    folder = env / "claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(repo))
    folder.mkdir(parents=True)
    (folder / f"{DEMO_SESSION}.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in recorder.entries), encoding="utf-8"
    )

    suggested = _tests(SuggestInput(run=DEMO_SESSION), no_progress).commands
    assert project.test in [c.command for c in suggested]

    out = _bisect(
        BisectInput(run=DEMO_SESSION, test=project.test, setup=project.setup), no_progress
    )

    detail = "\n".join(f"{p.step}: {p.verdict}\n{p.output}" for p in out.probes)
    assert out.first_bad_step == bug, f"{out.result} {out.warnings}\n{detail}"
    if project.names_failures:
        failure = next(p for p in out.probes if p.step == bug)
        assert failing_tests(failure.output), failure.output
