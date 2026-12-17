"""Read source facts for an acceptance run; never load application settings/data."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "Agent_Server"


def git(*arguments):
    result = subprocess.run(["git", *arguments], cwd=ROOT, capture_output=True, check=True)
    return result.stdout.decode("utf-8").strip()


def product_fingerprint():
    paths = [*SERVER.joinpath("src").rglob("*.py"), *SERVER.joinpath("alembic").rglob("*.py")]
    web = ROOT / "agent_web"
    paths += [path for folder in ("src", "electron") for path in web.joinpath(folder).rglob("*")
              if path.is_file() and path.suffix in {".ts", ".vue", ".js", ".mjs", ".css"}]
    paths += [SERVER / "pyproject.toml", SERVER / "alembic.ini", web / "package.json", web / "package-lock.json", web / "vite.config.ts"]
    entries = [{"path": path.relative_to(ROOT).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
               for path in sorted(paths) if "__pycache__" not in path.parts and path.is_file()]
    return {"sha256": hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest(), "files": entries}


def verify_history(history, target, roots):
    """Only inspect the pinned JUnit bytes. A match says nothing about this checkout."""
    if not roots:
        return "not_checked"
    name = history["file"]
    if Path(name).name != name or not name.endswith(".xml"):
        raise ValueError("Expected a JUnit filename in the v4 catalogue")
    files = [root / name for root in roots if (root / name).is_file()]
    if not files:
        return "missing"
    if len(files) != 1:
        return "ambiguous"
    raw = files[0].read_bytes()
    if hashlib.sha256(raw).hexdigest() != history["sha256"]:
        return "digest_mismatch"
    module, test = target.split("::")
    classname = module.removesuffix(".py").replace("/", ".")
    cases = [case for case in ET.fromstring(raw).iter("testcase")
             if case.get("classname") == classname and case.get("name", "").partition("[")[0] == test]
    if not cases or len(cases) != history["passed"] or any(
            case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped")):
        return "scope_mismatch"
    return "matched"


def mode_inventory(path, catalogue, roots):
    text = path.read_text(encoding="utf-8")
    # Read manifest literals only. Some unrelated fields import Skill registries.
    manifest, = (node.value for node in ast.parse(text).body if isinstance(node, ast.Assign)
                 and any(getattr(target, "id", None) == "MODE_MANIFEST" for target in node.targets))
    fields = {key.value: ast.literal_eval(value) for key, value in zip(manifest.keys, manifest.values)
              if isinstance(key, ast.Constant) and key.value in {"key", "harness_key", "placeholder"}}
    if fields["placeholder"]:
        acceptance = {"status": "placeholder", "required": False}
    else:
        check = catalogue[fields["key"]]
        history = check["history"]
        acceptance = {**check, "required": True, "status": "not_run",
                      "history": {**history, "verification": verify_history(history, check["target"], roots)}}
    return {**fields, "module": path.parent.name, "source": path.relative_to(ROOT).as_posix(),
            "has_runtime_module": path.with_name("runtime.py").exists(),
            "manifest_sha256": hashlib.sha256(text.encode()).hexdigest(), "acceptance": acceptance}


def inventory(evidence_roots=()):
    routes = []
    for path in sorted(SERVER.joinpath("src/api/routes").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prefixes = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") == "APIRouter":
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        prefixes[target.id] = next((kw.value.value for kw in node.value.keywords
                                                   if kw.arg == "prefix" and isinstance(kw.value, ast.Constant)), "")
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
                    continue
                method = decorator.func.attr
                if method not in {"get", "post", "put", "patch", "delete", "options", "head"}:
                    continue
                if not decorator.args or not isinstance(decorator.args[0], ast.Constant):
                    continue
                router = getattr(decorator.func.value, "id", "")
                routes.append({"module": path.stem, "router": router, "method": method.upper(),
                               "path": prefixes.get(router, "") + decorator.args[0].value,
                               "source": path.relative_to(ROOT).as_posix(), "line": node.lineno})
    main = ast.parse(SERVER.joinpath("src/main.py").read_text(encoding="utf-8"))
    included = [node.args[0].id for node in ast.walk(main)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "include_router" and node.args and isinstance(node.args[0], ast.Name)]
    web_source = ROOT.joinpath("agent_web/src/router/index.ts").read_text(encoding="utf-8")
    web_routes = re.findall(r'path:\s*"([^"]+)"', web_source)
    raw_catalogue = Path(__file__).with_name("framework_mode_acceptance_v4.json").read_bytes()
    catalogue = json.loads(raw_catalogue)
    modes = [mode_inventory(path, catalogue, evidence_roots)
             for path in sorted(SERVER.joinpath("src/modes").glob("*/manifest.py"))]
    checklist = ROOT.joinpath("系统问题清单_2026-09-20.md").read_text(encoding="utf-8")
    body = checklist.split("## 一、P0", 1)[1].split("## 五、", 1)[0]
    findings = []
    for line in body.splitlines():
        match = re.match(r"\|\s*(P[012]-\d+)\s*\|\s*([^|]+)\|", line)
        if match:
            findings.append({"id": match[1], "current_heading": match[2].strip(), "full_row": line})
    return {"captured_at_utc": datetime.now(UTC).isoformat(), "commit": git("rev-parse", "HEAD"),
            "registered_router_count": len(included), "registered_routers": included,
            "route_definitions": routes, "web_paths": web_routes, "mode_manifests": modes,
            "framework_catalogue_sha256": hashlib.sha256(raw_catalogue).hexdigest(),
            "skills_on_disk": len(list(SERVER.joinpath("src/SKILLS").glob("*/SKILL.md"))),
            "test_files": sorted(path.name for path in SERVER.joinpath("tests").glob("test_*.py")),
            "findings": findings, "product_fingerprint": product_fingerprint(), "release_ready": False,
            "limitations": ["AST counts describe source, not running deployment or successful functions.",
                            "has_runtime_module is not proof a mode is usable; inspect tool/runtime wiring."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--evidence-root", type=Path, action="append", default=[],
                        help="Check named historical JUnit files only. Repeat for separate archives.")
    args = parser.parse_args()
    result = inventory(args.evidence_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
    print(json.dumps({"commit": result["commit"], "routers": result["registered_router_count"],
                      "route_definitions": len(result["route_definitions"]), "web_paths": len(result["web_paths"]),
                      "modes": len(result["mode_manifests"]), "skills_on_disk": result["skills_on_disk"]}))
    for row in result["findings"]:
        heading = row["current_heading"]
        if any(word in heading for word in ("部分", "未完成", "待", "未统一", "未验证", "未关闭", "条件风险", "待定性")):
            print(row["id"], heading[:110])


if __name__ == "__main__":
    main()
