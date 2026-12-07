"""Read-only local checks. No app imports, network calls, orders or publishing.
Exit 0: selected static checks passed; 1: failures; 2: incomplete checks.
This does not establish that the live service is healthy.
"""
from __future__ import annotations
import ast
import hashlib
import importlib.metadata
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def inspect(root: Path) -> dict:
    rows = []
    def add(name, status, **details):
        rows.append(dict(check=name, status=status, **details))
    stock = (root / "kis_api.py").is_file()
    social = (root / "social" / "main.py").is_file()
    if not stock and not social:
        return {"checks": [{"check": "project", "status": "FAIL"}], "overall": "FAIL"}
    paths = sorted(root.glob("*.py"))
    for folder in ("social", "tests", "scripts"):
        paths.extend(sorted((root / folder).glob("*.py")))
    digest = hashlib.sha256()
    errors = []
    for path in paths:
        rel = path.relative_to(root).as_posix()
        try:
            data = path.read_bytes()
            digest.update(rel.encode() + b"\0" + data + b"\0")
            ast.parse(data.decode("utf-8-sig"), filename=rel)
        except (OSError, UnicodeError, SyntaxError) as exc:
            errors.append({"file": rel, "type": type(exc).__name__, "line": getattr(exc, "lineno", None)})
    add("python_syntax", "FAIL" if errors else "PASS", files=len(paths), errors=errors)
    packages = ["requests", "python-dotenv", "PyYAML", "pandas", "numpy", "holidays", "tzdata"] if stock else ["Pillow"]
    for package in packages:
        try:
            add("dependency:" + package, "PASS", version=importlib.metadata.version(package))
        except importlib.metadata.PackageNotFoundError:
            add("dependency:" + package, "FAIL")
    if social:
        try:
            cfg = json.loads((root / "config.json").read_text(encoding="utf-8-sig"))
            valid = isinstance(cfg, dict)
            for key in ("x", "instagram", "naver"):
                entry = cfg.get(key, {}) if isinstance(cfg, dict) else None
                valid = valid and isinstance(entry, dict) and ("enabled" not in entry or isinstance(entry["enabled"], bool))
            add("config_json_and_enabled_types", "PASS" if valid else "FAIL")
        except FileNotFoundError:
            add("config_json_and_enabled_types", "UNVERIFIED", reason="configuration missing")
        except (OSError, UnicodeError, ValueError):
            add("config_json_and_enabled_types", "FAIL", reason="configuration unreadable or invalid JSON")
    else:
        for name in ("config.yaml", ".env"):
            add("presence:" + name, "PASS" if (root / name).is_file() else "UNVERIFIED")
    statuses = {r["status"] for r in rows}
    overall = "FAIL" if "FAIL" in statuses else "UNVERIFIED" if "UNVERIFIED" in statuses else "PASS"
    return {"checked_at_utc": datetime.now(timezone.utc).isoformat(), "overall": overall,
            "scope": "static checks only; dependency presence does not prove version compatibility",
            "source_sha256": digest.hexdigest(), "checks": rows,
            "runtime": {k: "UNVERIFIED" for k in ("schedule_enabled", "currently_running", "last_run_success", "next_run", "core_function", "running_version")}}


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    result = inspect(root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"PASS": 0, "FAIL": 1, "UNVERIFIED": 2}[result["overall"]]


if __name__ == "__main__":
    sys.exit(main())
