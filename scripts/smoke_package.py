"""Cross-platform installed-wheel smoke check, never importing from the checkout."""
import json
import os
import socket
from pathlib import Path
import subprocess
import sys
import tempfile
import venv


def main():
    wheels = list(Path(sys.argv[1]).resolve().glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("Use a clean dist directory containing exactly one wheel")
    with tempfile.TemporaryDirectory(prefix="oat-package-") as tmp, socket.socket() as unavailable:
        # Choose an unused loopback port. Release it immediately before probing:
        # some kernels silently drop connections to bound non-listening sockets.
        # Windows refusal can take over a second; allow time to classify it.
        unavailable.bind(("127.0.0.1", 0))
        endpoint = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
        root = Path(tmp)
        venv.EnvBuilder(with_pip=True).create(root / "venv")
        binary = root / "venv" / ("Scripts" if os.name == "nt" else "bin")
        python = binary / ("python.exe" if os.name == "nt" else "python")
        cli = binary / ("ouragentteams.exe" if os.name == "nt" else "ouragentteams")
        env = {**os.environ, "OURAGENTTEAMS_HOME": str(root / "home"), "OURAGENTTEAMS_LOCAL_ONLY": "1", "PYTHONUTF8": "1"}
        env.pop("PYTHONPATH", None)
        def run(args):
            return subprocess.run([str(a) for a in args], cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=240)
        install = run([python, "-m", "pip", "install", wheels[0]])
        if install.returncode:
            raise RuntimeError(install.stdout + install.stderr)
        for args in [[cli,"--version"], [cli,"--help"], [cli,"init","--yes","--configure-only","--provider","ollama",
                "--base-url",endpoint,"--model","ci-model"], [cli,"config","list-workers"]]:
            result = run(args)
            if result.returncode:
                raise RuntimeError(result.stdout + result.stderr)
        unavailable.close()
        diagnostic = run([cli,"doctor","--json","--timeout","10"])
        assert diagnostic.returncode == 1 and json.loads(diagnostic.stdout)["models"][0]["status"] == "service_unreachable", (diagnostic.returncode, diagnostic.stdout, diagnostic.stderr)
        assert not (root / "home/data/onboarding/state.json").exists()  # Config-only is never readiness.
        check = run([python,"-m","pip","check"])
        assert check.returncode == 0, check.stdout
        print("Installed CLI, configuration, negative diagnosis and dependencies verified on", sys.platform)


if __name__ == "__main__":
    main()
