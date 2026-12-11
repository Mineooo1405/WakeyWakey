"""Read-only probes used by ``wakey project init``.

Every probe is one shell line on the server, prefixed with ``umask 077`` by the
transport (AGENTS.md 6.6).  Nothing is written; the results only fill in the
project file on the laptop.
"""
from __future__ import annotations

from typing import Any, Callable

Shell = Callable[[str], "tuple[int, str, str]"]


class ProbeError(RuntimeError):
    pass


def _call(shell: Shell, script: str) -> tuple[int, str]:
    rc, out, err = shell(script)
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    if isinstance(err, bytes):
        err = err.decode(errors="replace")
    return int(rc), (out or "").strip()


def probe(shell: Shell, *, repo: str = "", data_root: str = "",
          workdir: str = "") -> dict[str, Any]:
    """Owner, data dir, GPU ids, images and whether the repo dir exists."""
    probes: list[dict[str, Any]] = []

    def run(name: str, script: str) -> tuple[int, str]:
        rc, out = _call(shell, script)
        probes.append({"name": name, "script": script, "rc": rc, "out": out[-400:]})
        return rc, out

    rc, owner = run("owner", "id -un")
    if rc != 0 or not owner:
        raise ProbeError("could not read the server login name (id -un)")
    owner = owner.splitlines()[0].strip()

    root = data_root or f"/data/{owner}"
    rc, answer = run("data_root", f"test -d {root} && echo yes || echo no")
    if answer != "yes":
        raise ProbeError(f"{root} is not a directory on the server; pass --data-root")

    rc, gpu_text = run("gpus", "nvidia-smi --query-gpu=index --format=csv,noheader,nounits "
                               "2>/dev/null")
    gpu_ids = []
    if rc == 0:
        for line in gpu_text.splitlines():
            line = line.strip()
            if line.isdigit():
                gpu_ids.append(int(line))

    rc, image_text = run("images", "docker images --format '{{.ID}} {{.Repository}}:{{.Tag}}' "
                                   "2>/dev/null | grep -v '<none>' | head -n 25")
    image_rows = []
    if rc == 0:
        for line in image_text.splitlines():
            parts = line.split(None, 1)
            if not parts:
                continue
            image_rows.append({"id": parts[0].strip(),
                               "tag": parts[1].strip() if len(parts) > 1 else ""})
    images = [row["tag"] for row in image_rows if row["tag"]]

    work = workdir
    if not work and repo:
        base = repo.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if base:
            work = f"{root}/{base}"
    work_exists = False
    if work:
        _, answer = run("workdir", f"test -d {work} && echo yes || echo no")
        work_exists = answer == "yes"

    return {"owner": owner, "data_root": root, "gpu_ids": sorted(set(gpu_ids)),
            "images": images, "image_rows": image_rows, "workdir": work,
            "workdir_exists": work_exists, "probes": probes}
