import json
import os
import re
import subprocess
import sys
import tomllib
 
# Report values are untrusted: allow only expected characters, first char must not be "-"
SAFE = re.compile(r"^[@A-Za-z0-9][@A-Za-z0-9._/+-]{0,199}$")
 
 
# Converts a version stirng into a tuple for comparision ("2.10.0" -> (2, 10, 0))
def parse_version(v):
    parts = v.split(".")
    return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else None
 
 
# Picks the smallest fixed version with the same major version, None if there is none
def choose_fix(installed, fixed):
    inst = parse_version(installed)
    candidates = [(parse_version(f.strip()), f.strip()) for f in (fixed or "").split(",")]
    candidates = [c for c in candidates if inst and c[0] and c[0] > inst and c[0][0] == inst[0]]
    return min(candidates)[1] if candidates else None
 
 
# reads the current lockfile and checks if the package (same major) is stil below the fixed version
def still_vulnerable(target, pkg_type, package, installed, fix):
    if not os.path.exists(target):
        return True
    if pkg_type == "uv":
        with open(target, "rb") as f:
            versions = [p.get("version", "") for p in tomllib.load(f).get("package", []) if p.get("name") == package]
    else:
        with open(target, encoding="utf-8") as f:
            packages = json.load(f).get("packages", {})
        versions = [d.get("version", "") for path, d in packages.items() if path.endswith("node_modules/" + package)]
    major = parse_version(installed)[0]
    return any(parse_version(v) is None or (parse_version(v)[0] == major and parse_version(v) < parse_version(fix))
               for v in versions)
 
 
# Loads the report but aborts if it does not belong to the commit of the verified Trivy run
report = json.load(open(sys.argv[1], encoding="utf-8"))
if (report.get("Metadata") or {}).get("Commit") != os.environ.get("EXPECTED_SHA"):
    sys.exit("Report does not belong to the commit of the Trivy run. Aborting.")
 
updated = []
failed = []
 
# Iteration over all scaned lockfiles, skips OS packages and unsafe paths
for result in report.get("Results") or []:
    if result.get("Class") != "lang-pkgs":
        continue
    target, pkg_type = result.get("Target", ""), result.get("Type", "")
    folder = os.path.dirname(target) or "."
    if not SAFE.match(target) or ".." in target:
        continue
 
    # Iterates over all findings of this lockfile and skips invalid values
    for vuln in result.get("Vulnerabilities") or []:
        package, installed = vuln.get("PkgName", ""), vuln.get("InstalledVersion", "")
        if not (SAFE.match(package) and SAFE.match(installed)):
            continue
 
        # Reports findings without a fix in the same major version or with unsupported ecosystems
        fix = choose_fix(installed, vuln.get("FixedVersion"))
        if fix is None:
            print(f"Manual review: {package} {installed} in {target}")
            continue
        if pkg_type not in ("uv", "npm"):
            print(f"Manual review: {package} ({pkg_type} not supported)")
            continue
 
        # Skips packages that are already high enough (prevents downgrades)
        if not still_vulnerable(target, pkg_type, package, installed, fix):
            continue
 
        # Builds the update command (list without shell, so report values can't inject commands)
        if pkg_type == "uv":
            cmd, cwd = ["uv", "lock", "--project", folder, "--upgrade-package", f"{package}=={fix}"], None
        else:
            cmd, cwd = ["npm", "update", package, "--package-lock-only", "--ignore-scripts"], folder
 
        # Runs the update and checks the lockfile afterwards (npm may report success without changes)
        print("Running:", " ".join(cmd))
        subprocess.run(cmd, cwd=cwd)
        if still_vulnerable(target, pkg_type, package, installed, fix):
            print(f"::warning::Update failed: {package} in {target}")
            failed.append(package)
        else:
            updated.append(package)
 
# Reports failed updates, fails the step only if nothing was updated (successful updates still get a PR)
if failed:
    print(f"::warning::Failed updates: {', '.join(failed)}")
    if not updated:
        sys.exit("No update succeeded.")