import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile
from time import monotonic, sleep
from uuid import uuid4


CRONJOB = (Path(__file__).resolve().parents[1]
           / "kubernetes/apps/immich/config/partner-sync-cronjob.yaml")
CONFIG_DIR = "/etc/immich-partner-sync"
KEY_DIR = "/run/secrets/immich-partner-sync"
JOURNAL_DIR = "/var/lib/immich-partner-sync"
MOCK_HOST = "partner-sync.invalid"
MOCK_PORT = 2283


def docker(*args):
    try:
        with tempfile.TemporaryDirectory(prefix="immich-docker-config-", dir="/tmp") as config:
            return subprocess.run(
                ["env", "-u", "DOCKER_CONTEXT", "docker", "-H", "unix:///var/run/docker.sock",
                 "--config", config, *args],
                capture_output=True, timeout=30,
            )
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit("Isolated Docker command could not complete") from None


def docker_run(*args, network="none", detach=False):
    return docker(
        "run", "--detach" if detach else "--rm", "--pull=never", "--platform=linux/amd64",
        f"--network={network}",
        "--read-only", "--user=65532:65532", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--log-driver=none", *args,
    )


def config_test(*, config_only):
    import yaml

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
                "journal_path": f"{JOURNAL_DIR}/delivery.sqlite",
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

        if not config_only:
            sync = next(c for c in pod["containers"] if c["name"] == "sync")
            rehearsal(root, out_dir, sync)


def check_routes(stdout: str, stderr: str, status: int) -> bool:
    if status != 0 or stderr.strip():
        return False
    summaries = [line for line in stdout.splitlines()
                 if not re.fullmatch(r"(?:A->B|B->A) [0-9a-f-]{36} potential-candidate", line)]
    return sorted(summaries) == [
        "A->B dry-run: 1 potential candidates, 0 blocked",
        "B->A dry-run: 1 potential candidates, 0 blocked",
    ]


def route_assertions():
    a = 'A->B dry-run: 1 potential candidates, 0 blocked\n'
    b = 'B->A dry-run: 1 potential candidates, 0 blocked\n'
    assert check_routes(a + b, '', 0)
    assert not check_routes(a, 'B->A skipped: unstable selection', 0)
    assert not check_routes(a + a, '', 0)
    assert not check_routes(a + b, '', 1)
    assert check_routes(a + f'A->B {uuid4()} potential-candidate\n' + b, '\n', 0)
    assert not check_routes(a + b + a, '', 0)
    assert not check_routes(a + b + 'B->A dry-run: 0 potential candidates, 1 blocked\n', '', 0)
    assert not check_routes(a + b + 'B->A skipped: unstable selection\n', '', 0)
    assert not check_routes(a + b, 'error', 0)


def mock_api():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    config = json.loads(Path(CONFIG_DIR, "config.json").read_text())
    accounts = {Path(KEY_DIR, letter).read_text(): (letter, config[f"account_{letter}"])
                for letter in "ab"}
    assets = {letter: str(uuid4()) for letter in "ab"}

    def record(event):
        with open("/requests", "a", encoding="ascii") as transcript:
            print(event, file=transcript)

    class API(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *_):
            pass

        def send_error(self, code, message=None, explain=None):
            record("rejected")
            super().send_error(code)

        def do_GET(self):
            key = self.headers.get("x-api-key")
            if self.headers.get("Host") != f"{MOCK_HOST}:{MOCK_PORT}" or key not in accounts:
                return self.send_error(403)
            letter, account = accounts[key]
            owner, album = account["user_id"], account["send_album_id"]
            match self.command, self.path:
                case "GET", "/api/users/me":
                    event, response = "user", {"id": owner}
                case "GET", path if path == f"/api/albums/{album}":
                    event, response = "album", {
                        "id": album, "albumName": "To share" if letter == "a" else "Odoslať",
                        "assetCount": 1,
                        "updatedAt": "2026-01-01T00:00:00.000Z", "shared": False,
                        "hasSharedLink": False, "albumUsers": [{"role": "owner", "user": {"id": owner}}],
                    }
                case "POST", "/api/search/metadata":
                    try:
                        length = int(self.headers["Content-Length"])
                        if not 0 < length <= 4096:
                            return self.send_error(400)
                        request = json.loads(self.rfile.read(length))
                        if request["filter"]["albumIds"]["any"] != [album]:
                            return self.send_error(400)
                    except (ValueError, KeyError, TypeError):
                        return self.send_error(400)
                    event, response = "search", {"assets": {
                        "count": 1, "nextCursor": None, "nextPage": None, "items": [{
                            "id": assets[letter], "ownerId": owner, "type": "IMAGE",
                            "visibility": "timeline", "isTrashed": False, "isOffline": False,
                            "isEdited": False, "livePhotoVideoId": None, "originalFileName": "synthetic.jpg",
                        }],
                    }}
                case _:
                    return self.send_error(404)
            data = json.dumps(response).encode()
            record(f"{letter}:{event}")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

    with HTTPServer(("127.0.0.1", MOCK_PORT), API) as server:
        record("ready")
        server.serve_forever()


def rehearsal(root, config_dir, sync):
    config_mount = f"type=bind,src={config_dir},dst={CONFIG_DIR}"
    image = sync["image"]
    apply_args = sync["args"]
    assert apply_args == ["--config", f"{CONFIG_DIR}/config.json", "--apply"]
    config_args = [*apply_args[:-1], "--dry-run"]
    result = docker_run(
        "--mount", config_mount, "--entrypoint", "/usr/bin/perl", image,
        "-i", "-MJSON::PP", "-pe",
        f'$config = decode_json($_); $config->{{server_url}} = "http://{MOCK_HOST}:{MOCK_PORT}"; '
        '$_ = encode_json($config);', config_args[1],
    )
    assert result.returncode == 0 and not result.stderr, "Could not set the synthetic origin"
    assert (config_dir / "config.json").stat().st_mode & 0o777 == 0o600

    keys = root / "keys"
    keys.mkdir()
    keys.chmod(0o755)
    tokens = {letter: f"synthetic-{uuid4()}" for letter in "ab"}

    for letter, token in tokens.items():
        path = keys / letter
        path.write_text(token, encoding="ascii")
        path.chmod(0o444)
    key_mount = f"type=bind,src={keys},dst={KEY_DIR},readonly"
    transcript = root / "requests"
    transcript.touch()
    transcript.chmod(0o666)

    bad_config = root / "bad-config"
    bad_config.mkdir()
    bad_config.chmod(0o755)
    (bad_config / "config.json").write_text("{", encoding="ascii")
    (bad_config / "config.json").chmod(0o444)

    name = root.name
    tmpdir = next(e["value"] for e in sync["env"] if e["name"] == "TMPDIR")

    def run_sync(directory, args, *, journal=None):
        options = ["--mount", f"type=bind,src={journal},dst={JOURNAL_DIR}"] if journal else []
        result = docker_run(
            "--name", name + "-job", "--mount", key_mount,
            "--mount", f"type=bind,src={directory},dst={CONFIG_DIR},readonly",
            "--tmpfs", "/scratch:rw,uid=65532,gid=65532,mode=0700,noexec",
            "--env", f"TMPDIR={tmpdir}", *options, image, *args,
            network="none" if journal else f"container:{name}",
        )
        assert all(t.encode("ascii") not in result.stdout + result.stderr for t in tokens.values()), (
            "CLI output contains a token"
        )
        return result

    def fails_before_http(directory, args, reason):
        before = transcript.read_text()
        result = run_sync(directory, args)
        assert transcript.read_text() == before, f"{reason}: reached HTTP"
        assert result.returncode == 2 and not result.stdout and result.stderr == (
            f"config: {reason}\n".encode("ascii")
        ), f"Expected config error: {reason}"

    mock_script = root / "mock.py"
    mock_script.write_bytes(Path(__file__).read_bytes())
    mock_script.chmod(0o444)

    started = False
    try:
        server = docker_run(
            "--name", name, "--add-host", f"{MOCK_HOST}:127.0.0.1",
            "--mount", config_mount + ",readonly", "--mount", key_mount,
            "--mount", f"type=bind,src={transcript},dst=/requests",
            "--mount", f"type=bind,src={mock_script},dst=/fixture/mock.py,readonly",
            "--entrypoint", "python3", "python:3.12-slim",
            "-c", "import runpy; runpy.run_path('/fixture/mock.py')['mock_api']()", detach=True,
        )
        assert server.returncode == 0, "Could not start mock; check for local python:3.12-slim"
        started = True
        deadline = monotonic() + 5
        while not transcript.stat().st_size and monotonic() < deadline:
            sleep(0.05)
        assert transcript.read_text() == "ready\n", "Mock did not become ready"

        result = run_sync(config_dir, config_args)
        assert check_routes(result.stdout.decode(), result.stderr.decode(), result.returncode), (
            "Expected one successful dry-run summary per route and no errors"
        )
        assert set(transcript.read_text().splitlines()[1:]) == {
            f"{letter}:{event}" for letter in "ab" for event in ("user", "album", "search")
        }, "Unexpected requests in dry-run"

        fails_before_http(bad_config, config_args, "invalid config JSON")
        before = transcript.read_text()
        result = run_sync(config_dir, apply_args)
        assert transcript.read_text() == before, "Apply without its journal mount reached HTTP"
        assert result.returncode == 1 and not result.stdout and result.stderr == (
            b"journal: cannot read or write delivery journal\n"
        ), "Apply did not reject a missing journal mount"
        (keys / "b").unlink()
        fails_before_http(config_dir, config_args, "invalid account B IDs or key file")

        (keys / "b").write_text(tokens["b"], encoding="ascii")
        (keys / "b").chmod(0o444)
        result = docker_run(
            "--mount", config_mount, "--entrypoint", "/usr/bin/perl", image,
            "-i", "-MJSON::PP", "-pe",
            '$c = decode_json($_); $c->{server_url} = "http://127.0.0.1:2283"; $_ = encode_json($c);',
            apply_args[1],
        )
        assert result.returncode == 0 and not result.stderr, "Could not set isolated apply origin"
        journal = root / "journal"
        journal.mkdir()
        journal.chmod(0o777)
        marker = b"journal: initialized new delivery history"
        database = journal / "delivery.sqlite"
        for fresh in (True, False):
            result = run_sync(config_dir, apply_args, journal=journal)
            assert result.returncode == 1 and b"connection failed or timed out" in result.stderr, (
                "Mounted apply did not open the journal before the expected connection failure"
            )
            assert (marker in result.stderr) == fresh and database.stat().st_size > 0, (
                "Mounted apply did not initialize and reuse its journal"
            )
    finally:
        try:
            docker("rm", "--force", name + "-job")
        finally:
            removed = docker("rm", "--force", name)
            assert not started or removed.returncode == 0, "Could not remove the mock container"


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without Python optimization; assertions are required")
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-only", action="store_true")
    options = parser.parse_args()
    route_assertions()
    config_test(config_only=options.config_only)
    print("Config initialization: 7 cases passed")
    if not options.config_only:
        print("Mounted CLI rehearsal: 6 cases passed")
