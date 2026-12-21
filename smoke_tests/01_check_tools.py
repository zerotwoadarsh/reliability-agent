"""Smoke test 1: required tools are installed."""
import shutil, subprocess, sys

ok = True
def check(name, passed, detail=""):
    global ok
    print(f"[{'PASS' if passed else 'FAIL'}] {name} {detail}")
    ok = ok and passed

check("Python >= 3.11", sys.version_info >= (3, 11), f"(found {sys.version.split()[0]})")
for tool in ["docker", "astro", "dbt", "git"]:
    check(tool, shutil.which(tool) is not None)

if shutil.which("docker"):
    r = subprocess.run(["docker", "info"], capture_output=True, text=True)
    check("Docker daemon running", r.returncode == 0, "" if r.returncode == 0 else "(start Docker Desktop)")

print("\nNext: in airflow/ run `astro dev init` (first time) then `astro dev start`.")
sys.exit(0 if ok else 1)
