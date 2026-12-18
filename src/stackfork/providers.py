"""Where the machines run. cli.py asks a provider for six things: build an
image, make a machine from it, run a script on it, send it files, save it
while it runs, start a copy from the save, and shut a machine down.

Each provider imports its own SDK only when it is used.
"""

from __future__ import annotations

import base64
import math
import os
import pathlib
import shlex
import sys
import tarfile
import tempfile

CHUNK = 40_000

# Rough compute price per second, by provider.
RATES = {
    # Modal VM compute (4 vCPU, 8 GiB RAM ~ $0.00007/s)
    "modal": {"vcpu_s": 0.0000131, "gib_s": 0.00000222},
    # E2B usage price, from https://e2b.dev/pricing (December 2026)
    "e2b": {"vcpu_s": 0.000014, "gib_s": 0.0000045},
}

E2B_KEY_MISSING = "Set E2B_API_KEY to run on E2B (get a key at https://e2b.dev)."


def build_failed_line(world: dict, e: Exception) -> str:
    """One plain line for a failed Modal image build, saying how to see its full log."""
    image_id = getattr(e, "image_id", "")
    profile = os.environ.get("MODAL_PROFILE")
    prefix = f"MODAL_PROFILE={profile} " if profile else ""
    where = f"to see all of it again, run {prefix}modal image logs {image_id} --all" if image_id else "it is also on the Modal dashboard"
    return (
        f"[{world['name']}] The image build failed. Its log is above ({where}); "
        "fix the failing step in pre_copy_commands or post_copy_commands and run again."
    )


class Modal:
    name = "modal"

    def __init__(self, world: dict):
        if world.get("modal_profile"):
            os.environ.setdefault("MODAL_PROFILE", world["modal_profile"])
        self.world = world
        self.app_name = world.get("modal_app", "stackfork")
        self._app = None

    def notes(self, cpu: float, mem: int) -> list[str]:
        return []

    def _get_app(self):
        import modal

        if self._app is None:
            self._app = modal.App.lookup(self.app_name, create_if_missing=True)
        return self._app

    def build_image(self, plan: dict, cpu: float, mem: int, name: str):
        import modal

        app = self._get_app()
        img = modal.Image.from_registry(plan["base_image"], add_python=plan["python_version"]).env(plan["env"])
        if plan["pre_cmds"]:
            img = img.run_commands(*plan["pre_cmds"])
        if plan["repo"] is not None:
            img = img.add_local_dir(str(plan["repo"]), remote_path=plan["remote_dir"], copy=True, ignore=plan["ignore"])
        if plan["post_cmds"]:
            img = img.run_commands(*plan["post_cmds"])
        try:
            with modal.enable_output():
                img.build(app)
        except modal.exception.ImageBuildError as e:
            print(build_failed_line(self.world, e), flush=True)
            sys.exit(1)
        return img

    def create(self, image, cpu: float, mem: int, timeout: int):
        import modal

        return modal.Sandbox.create(
            app=self._get_app(),
            image=image,
            runtime="vm",
            cpu=cpu,
            memory=mem,
            timeout=timeout,
            _experimental_enable_snapshot=True,
        )

    def exec(self, sb, user: str | None, script: str, timeout: int = 300) -> tuple[int, str, str]:
        if user:
            proc = sb.exec("su", "-", user, "-c", script, timeout=timeout)
        else:
            proc = sb.exec("bash", "-lc", script, timeout=timeout)
        out = proc.stdout.read()
        err = proc.stderr.read()
        rc = proc.wait()
        return rc, out, err

    def send(self, sb, tar_bytes: bytes) -> str:
        """Puts the changes on the machine. Returns the base64 to inline into the
        fork script when it is small, else writes /tmp/stackfork.part.* and returns ""."""
        b64 = base64.b64encode(tar_bytes).decode("ascii")
        if len(b64) <= CHUNK:
            return b64
        parts = [b64[k : k + CHUNK] for k in range(0, len(b64), CHUNK)]
        for n, part in enumerate(parts):
            p = sb.exec("sh", "-c", f"printf %s '{part}' > /tmp/stackfork.part.{n:05d}", timeout=30)
            p.stdout.read()
            if p.wait() != 0:
                raise RuntimeError("diff chunk upload failed")
        return ""

    def save(self, sb) -> str:
        return sb._experimental_snapshot().object_id

    def from_save(self, save_id: str, timeout: int):
        import modal

        snap = modal.SandboxSnapshot.from_id(save_id)
        return modal.Sandbox._experimental_from_snapshot(snap)

    def machine_id(self, sb) -> str:
        return sb.object_id

    def terminate(self, sb):
        sb.terminate()

    def state_extra(self) -> dict:
        return {"modal_app": self.app_name}


class E2B:
    """E2B sandboxes. Written against the e2b 2.68.0 Python SDK."""

    name = "e2b"

    def __init__(self, world: dict):
        if not os.environ.get("E2B_API_KEY"):
            print(E2B_KEY_MISSING, file=sys.stderr, flush=True)
            sys.exit(2)
        try:
            import e2b  # noqa: F401
        except ImportError:
            print("E2B needs the e2b package, which needs Python 3.11 or newer.", file=sys.stderr, flush=True)
            sys.exit(2)
        self.world = world
        # Modal's image env stays set when the machine runs; E2B's template env
        # is for the build only, so each command gets it too.
        self.env = {"DEBIAN_FRONTEND": "noninteractive", **world.get("build_env", {})}

    @staticmethod
    def size(cpu: float, mem: int) -> tuple[int, int]:
        return max(1, math.ceil(cpu)), int(mem)

    def notes(self, cpu: float, mem: int) -> list[str]:
        out = ["E2B does not add Python to the image (python_version); install it in pre_copy_commands if your stack needs it."]
        cpu_count, _ = self.size(cpu, mem)
        if cpu_count != cpu:
            out.append(f"E2B takes whole CPUs, so this machine gets {cpu_count} instead of {cpu}.")
        return out

    def build_image(self, plan: dict, cpu: float, mem: int, name: str):
        from e2b import BuildException, Template, default_build_logger

        cpu_count, memory_mb = self.size(cpu, mem)
        with tempfile.TemporaryDirectory() as ctx:
            t = Template(file_context_path=ctx).from_image(plan["base_image"]).set_envs(self.env)
            for c in plan["pre_cmds"]:
                t = t.run_cmd(c, user="root")
            if plan["repo"] is not None:
                rd = shlex.quote(plan["remote_dir"])
                with tarfile.open(pathlib.Path(ctx) / "stackfork-repo.tar", "w") as tf:
                    for p in plan["files"]:
                        tf.add(pathlib.Path(plan["repo"]) / p, arcname=p, recursive=False)
                t = t.copy("stackfork-repo.tar", "/tmp/stackfork-repo.tar", user="root")
                t = t.run_cmd(
                    f"mkdir -p {rd} && tar -xf /tmp/stackfork-repo.tar --no-same-owner -C {rd} && rm -f /tmp/stackfork-repo.tar",
                    user="root",
                )
            for c in plan["post_cmds"]:
                t = t.run_cmd(c, user="root")
            try:
                info = Template.build(
                    t,
                    name,
                    cpu_count=cpu_count,
                    memory_mb=memory_mb,
                    on_build_logs=default_build_logger(),
                )
            except BuildException as e:
                print(
                    f"[{self.world['name']}] The image build failed: {e}. Its log is above; "
                    "fix the failing step in pre_copy_commands or post_copy_commands and run again.",
                    flush=True,
                )
                sys.exit(1)
        return info.template_id

    def create(self, image, cpu: float, mem: int, timeout: int):
        from e2b import Sandbox

        return Sandbox.create(template=image, timeout=timeout)

    def exec(self, sb, user: str | None, script: str, timeout: int = 300) -> tuple[int, str, str]:
        from e2b import CommandExitException

        cmd = f"su - {shlex.quote(user)} -c {shlex.quote(script)}" if user else script
        try:
            r = sb.commands.run(cmd, user="root", envs=self.env, timeout=timeout)
        except CommandExitException as e:
            return e.exit_code, e.stdout or "", e.stderr or ""
        return r.exit_code, r.stdout or "", r.stderr or ""

    def send(self, sb, tar_bytes: bytes) -> str:
        b64 = base64.b64encode(tar_bytes).decode("ascii")
        sb.files.write("/tmp/stackfork.part.00000", b64, user="root")
        return ""

    def save(self, sb) -> str:
        return sb.create_snapshot().snapshot_id

    def from_save(self, save_id: str, timeout: int):
        from e2b import Sandbox

        return Sandbox.create(template=save_id, timeout=timeout)

    def machine_id(self, sb) -> str:
        return sb.sandbox_id

    def terminate(self, sb):
        sb.kill()

    def state_extra(self) -> dict:
        return {}


PROVIDERS = {"modal": Modal, "e2b": E2B}


def provider_name(world: dict) -> str:
    name = world.get("provider", "modal")
    if name not in PROVIDERS:
        print(f"provider must be modal or e2b, not {name!r}.", file=sys.stderr, flush=True)
        sys.exit(2)
    return name


def get_provider(world: dict):
    return PROVIDERS[provider_name(world)](world)
