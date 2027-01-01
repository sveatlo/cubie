import argparse
import json
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

import yaml


CRONJOB = (Path(__file__).resolve().parents[1]
           / "kubernetes/apps/immich/config/partner-sync-cronjob.yaml")
CONFIG_DIR = "/etc/immich-partner-sync"


def docker_run(*args):
    try:
        return subprocess.run(
            ["env", "-u", "DOCKER_CONTEXT", "docker", "-H", "unix:///var/run/docker.sock",
             "run", "--rm", "--pull=never", "--platform=linux/amd64", "--network=none",
             "--read-only", "--user=65532:65532", "--cap-drop=ALL",
             "--security-opt=no-new-privileges", "--log-driver=none", *args],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit("Isolated Docker run could not complete") from None


def config_test():
    if not CRONJOB.is_file():
        raise SystemExit("CronJob manifest does not exist")
    cronjob = yaml.safe_load(CRONJOB.read_text())
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    configure = next(c for c in pod["initContainers"] if c["name"] == "configure")
    command, *args = configure["command"] + configure.get("args", [])
    image = configure["image"]
    ids = {key: str(uuid4()) for key in (
        "user_id_a", "user_id_b", "send_album_id_a", "send_album_id_b",
    )}

    with tempfile.TemporaryDirectory(prefix="immich-partner-sync-", dir="/tmp") as temp:
        root = Path(temp)
        id_dir = root / "ids"
        id_dir.mkdir()
        id_dir.chmod(0o755)

        def run_configure(values, out_dir, *, read_only=False):
            for key in ids:
                path = id_dir / key
                path.unlink(missing_ok=True)
                if key in values:
                    path.write_text(values[key], encoding="ascii")
                    path.chmod(0o444)
            out_dir.mkdir(exist_ok=True)
            out_dir.chmod(0o777)
            return docker_run(
                "--mount", f"type=bind,src={id_dir},dst=/ids,readonly",
                "--mount", f"type=bind,src={out_dir},dst={CONFIG_DIR}" +
                (",readonly" if read_only else ""),
                "--entrypoint", command, image, *args,
            )

        out_dir = root / "success"
        for phase in ("initialization", "reinitialization"):
            if phase == "reinitialization":
                ids["send_album_id_b"] = str(uuid4())
            result = run_configure(ids, out_dir)
            if result.returncode == 125:
                raise SystemExit("Docker could not start configure; check the daemon and pinned image")
            assert result.returncode == 0, f"{phase}: configure failed"
            assert not result.stdout and not result.stderr, f"{phase}: output was not silent"
            output = out_dir / "config.json"
            assert output.stat().st_mode & 0o777 == 0o600, f"{phase}: unsafe config mode"

            # The output is private to the container UID, not the host test runner.
            result = docker_run(
                "--mount", f"type=bind,src={out_dir},dst={CONFIG_DIR},readonly",
                "--entrypoint", "/usr/bin/perl", image, "-pe", "", f"{CONFIG_DIR}/config.json",
            )
            assert result.returncode == 0 and not result.stderr, f"{phase}: config read failed"
            config = json.loads(result.stdout)
            assert config == {
                "server_url": "http://immich-server.immich.svc.cluster.local.:2283",
                "allow_http": True, "apply_budget_seconds": 900,
                **{"account_" + k: {"user_id": ids["user_id_" + k],
                                    "send_album_id": ids["send_album_id_" + k],
                                    "api_key_file": "/run/secrets/immich-partner-sync/" + k}
                   for k in ("a", "b")},
            }, f"{phase}: config does not match the CLI contract"
            assert config["allow_http"] is True and type(config["apply_budget_seconds"]) is int, (
                f"{phase}: allow_http or apply_budget_seconds has the wrong JSON type"
            )

        cases = {
            "missing-file": {k: v for k, v in ids.items() if k != "user_id_a"},
            "invalid-uuid": {**ids, "user_id_a": ids["user_id_a"] + '"'},
            "duplicate-owners": {**ids, "user_id_b": ids["user_id_a"]},
            "duplicate-albums": {**ids, "send_album_id_b": ids["send_album_id_a"]},
            "read-only-output": ids,
        }
        for case, values in cases.items():
            target = root / case
            result = run_configure(values, target, read_only=case == "read-only-output")
            assert 0 < result.returncode < 125, f"{case}: expected configure to fail"
            assert not (target / "config.json").exists(), f"{case}: config was created"
            logs = result.stdout + result.stderr
            assert not any(v.encode("ascii") in logs for v in (*ids.values(), *values.values())), (
                f"{case}: logs contain IDs"
            )
            assert not result.stdout and result.stderr == (
                b"Unable to generate Immich partner sync config\n"
            ), f"{case}: expected a constant error"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-only", action="store_true", required=True)
    parser.parse_args()
    config_test()
    print("Config initialization: 7 cases passed")
