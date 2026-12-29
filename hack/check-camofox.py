import subprocess
from pathlib import Path

import yaml


HERMES = Path(__file__).resolve().parents[1] / "kubernetes/apps/ai/hermes"
PROBE = Path(__file__).with_suffix(".mjs")


def browser_runtime():
    rendered = subprocess.check_output(["kubectl", "kustomize", HERMES])
    runtimes = []
    for resource in yaml.safe_load_all(rendered):
        if resource["kind"] != "Deployment":
            continue
        pod = resource["spec"]["template"]["spec"]
        sidecar = next(c for c in pod["initContainers"] if c["name"] == "camofox")
        sizes = {v["name"]: v["emptyDir"]["sizeLimit"] for v in pod["volumes"]
                 if v["name"] in ("browser-tmp", "browser-shm")}
        runtimes.append((sidecar, sizes, pod["terminationGracePeriodSeconds"]))
    if len(runtimes) != 2 or runtimes[0] != runtimes[1]:
        raise ValueError("Expected the same Camofox runtime in both Hermes deployments")
    return runtimes[0]


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, **kwargs)


def smoke_test():
    browser, sizes, grace = browser_runtime()
    security = browser["securityContext"]
    mounts = {v["name"]: v["mountPath"] for v in browser["volumeMounts"]}
    env = [f"--env={e['name']}={e['value']}" for e in browser["env"]]
    command, *args = browser["command"]
    isolated = ["--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges"]
    cid = docker(
        "create", *isolated, f"--user={security['runAsUser']}:{security['runAsGroup']}",
        f"--memory={browser['resources']['limits']['memory'].removesuffix('i')}",
        f"--shm-size={sizes['browser-shm'].removesuffix('i')}",
        f"--tmpfs={mounts['browser-tmp']}:size={sizes['browser-tmp'].removesuffix('i')}",
        "--volume", mounts["browser-data"],
        *env, "--entrypoint", command, browser["image"], *args, *browser.get("args", []),
        stdout=subprocess.PIPE, text=True,
    ).stdout.strip()
    try:
        # Docker creates the anonymous volume as root, unlike the Pod's fsGroup mount.
        docker("run", "--rm", *isolated, "--volumes-from", cid, "--user=0:0",
               "--entrypoint=chmod", browser["image"], "1777", mounts["browser-data"])
        for phase in ("seed", "restore"):
            if phase == "restore":
                docker("stop", "--timeout", str(grace), cid)
                status = docker("inspect", "-f", "{{.State.ExitCode}}", cid, capture_output=True)
                if status.stdout.strip() != b"0":
                    raise RuntimeError(f"Camofox failed graceful shutdown: {status.stdout!r}")
            docker("start", cid)
            docker("exec", "-i", cid, "node", "--input-type=module", "-", phase,
                   input=PROBE.read_bytes(), timeout=120)
    except Exception:
        docker("logs", "--tail=80", cid)
        raise
    finally:
        docker("rm", "--force", "--volumes", cid)


if __name__ == "__main__":
    smoke_test()
