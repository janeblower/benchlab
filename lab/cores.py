"""The cores under test: where each binary comes from, how it is kept current and how it runs.

Pinned third-party cores are installed in cores/<name>/<version>/. Ours is built from a
git ref of the checkout this tool lives in. Explicit binary paths override these sources.
"""

import argparse
import hashlib
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
CORES_DIR = ROOT / "cores"
DEFAULT_REPO = pathlib.Path(os.environ.get("OURS_REPO") or ROOT.parent / "ours").resolve()
DEFAULT_TARGET_DIR = os.environ.get("CARGO_TARGET_DIR") or DEFAULT_REPO / "target"
MUSL = "x86_64-unknown-linux-musl"
# --ours-target: the static musl build by default, or the dynamic glibc one.
TARGETS = {"musl": MUSL, "gnu": "x86_64-unknown-linux-gnu"}

# family: the configuration dialect the core reads.
CORES = {
    "ours": {"family": "native", "title": "ours"},
    "baseline": {"family": "native", "title": "ours at --baseline-ref, for before/after rows", "optional": True},
    # The same binary as `ours`, its WireGuard endpoints in kernel mode.
    "ours-kernel": {"family": "native-kernel", "title": "ours, WireGuard in kernel mode", "optional": True},
    "sing-box": {"family": "singbox", "title": "sing-box"},
    "xray": {"family": "xray", "title": "Xray-core"},
    "tachyon": {"family": "singbox", "title": "tachyon-core", "unprivileged": True},
    # WireGuard implementations that are no proxies: lab/wgcore.py runs their interface.
    "wireguard-go": {"family": "wg", "mode": "wireguard-go", "title": "wireguard-go (--bin wireguard-go=PATH)",
                     "optional": True},
    "kernel-wg": {"family": "wg", "mode": "kernel", "title": "the kernel's WireGuard", "optional": True},
    "amneziawg-go": {"family": "awg", "mode": "amneziawg-go", "title": "amneziawg-go (--bin amneziawg-go=PATH)",
                     "optional": True},
    "kernel-awg": {"family": "awg-kernel", "mode": "kernel-awg", "title": "the amneziawg kernel module", "optional": True},
}
ALL = [name for name, spec in CORES.items() if not spec.get("optional")]


# Linux x86_64 release archives and extracted binaries, verified independently of the cache.
RELEASES = {
    "sing-box": {
        "repo": "SagerNet/sing-box",
        "version": "v1.14.7",
        "asset": "sing-box-1.14.7-linux-amd64.tar.gz",
        "member": "sing-box",
        "archive_sha256": "f75e976ec0159c7d4734708d66247303a3f5c923614aa37c5764bfd82e57b97a",
        "sha256": "9e78e52b356858f8175d60277010067b0962c85d80b07a9e641e9653153c3649",
    },
    "xray": {
        "repo": "XTLS/Xray-core",
        "version": "v26.11.9",
        "asset": "Xray-linux-64.zip",
        "member": "xray",
        "archive_sha256": "b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82",
        "sha256": "e87bce586acdb9136aa5b1f1d9c8db9f1ea1d145b6d86368c7f6f662f9f6a66d",
    },
    "tachyon": {
        "repo": "Dushnilin/tachyon-core",
        "version": "v0.6.9",
        "asset": "tachyon-core-linux-amd64-v0.6.9.tar.gz",
        "member": "tachyon-core-linux-amd64-v0.6.9",
        "archive_sha256": "1f28345a630df9a79ac89b0c1a5fd97ee6e53bd2c0cccdcd5e1096db93b9f131",
        "sha256": "2f3b41992e3d2824a726964c785af0c7c4de79052a11f3aef61dc6597bb98814",
    },
}


QUIET = False


def log(message, always=False):
    if QUIET and not always:
        return
    print(f"[cores] {message}", file=sys.stderr, flush=True)


def release_path(name):
    spec = RELEASES[name]
    return CORES_DIR / name / spec["version"] / spec["member"]


def installed_path(name):
    path = release_path(name)
    if path.is_file() and os.access(path, os.X_OK):
        if hashlib.sha256(path.read_bytes()).hexdigest() == RELEASES[name]["sha256"]:
            return path
    return None


def extract(archive_name, blob, member):
    data = None
    if archive_name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            for info in archive.infolist():
                if pathlib.PurePosixPath(info.filename).name == member:
                    data = archive.read(info)
                    break
    else:
        with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
            for info in archive.getmembers():
                base = pathlib.PurePosixPath(info.name).name
                if info.isfile() and (base == member or base.startswith(member + "-linux")):
                    data = archive.extractfile(info).read()
                    break
    if data is None:
        raise RuntimeError(f"{archive_name}: no {member} inside")
    return data


def confirm(question, assume_yes):
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        log(f"{question} -> no (not a terminal; drop --ask-update to install)")
        return False
    while True:
        answer = input(f"{question} [y/n] ").strip().lower()
        if answer in ("y", "yes", "д", "да"):
            return True
        if answer in ("n", "no", "н", "нет"):
            return False


def install(name):
    spec = RELEASES[name]
    asset = spec["asset"]
    url = f"https://github.com/{spec['repo']}/releases/download/{spec['version']}/{asset}"
    log(f"{name}: downloading {spec['version']} ({asset})")
    request = urllib.request.Request(url, headers={"User-Agent": "benchlab"})
    with urllib.request.urlopen(request, timeout=60) as response:
        blob = response.read()
    if hashlib.sha256(blob).hexdigest() != spec["archive_sha256"]:
        raise RuntimeError(f"SHA-256 mismatch for {asset}")
    binary = extract(asset, blob, spec["member"])
    if hashlib.sha256(binary).hexdigest() != spec["sha256"]:
        raise RuntimeError(f"SHA-256 mismatch for {spec['member']} in {asset}")
    dest = release_path(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temporary:
        pending = pathlib.Path(temporary.name)
        try:
            temporary.write(binary)
            temporary.close()
            pending.chmod(0o755)
            pending.replace(dest)
        finally:
            pending.unlink(missing_ok=True)
    log(f"{name}: installed {spec['version']}", always=True)
    return dest


def check_updates(names, offline=False, force=False, assume_yes=True):
    installed = {}
    for name in dict.fromkeys(names):
        if name not in RELEASES:
            continue
        tag = RELEASES[name]["version"]
        try:
            path = installed_path(name)
            if offline and path is None:
                raise RuntimeError(f"no verified cached {tag} and --offline forbids downloading it")
            if not offline and (path is None or force):
                if confirm(f"{name}: download pinned release {tag}?", assume_yes):
                    path = install(name)
                elif path is None:
                    raise RuntimeError("download declined")
        except (OSError, RuntimeError, tarfile.TarError, zipfile.BadZipFile) as error:
            raise SystemExit(f"{name}: {error}") from error
        installed[name] = {"path": str(path), "version": tag}
    return installed


def build_ours(repo, ref, target_dir, target="musl", features=""):
    """Builds the release binary of `ref` for `target` (a key of TARGETS) without touching the
    checkout's worktree."""
    repo = pathlib.Path(repo)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", f"{ref}^{{commit}}"],
                                  text=True).strip()
    name = sha[:12] if target == "musl" else f"{sha[:12]}-{target}"
    if features:
        name += "+" + features.replace(",", "+")
    dest = CORES_DIR / "ours" / name / "ours"
    if dest.exists():
        return dest, sha
    build_log_path = CORES_DIR / "ours" / "build.log"
    log(f"ours: building {ref} ({sha[:12]}, {target}), log in {build_log_path}", always=True)
    src = CORES_DIR / "ours" / "tree"
    shutil.rmtree(src, ignore_errors=True)
    src.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", sha], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(src, filter="data")
    # The archive dates files to their commit, so an older ref looks older than the shared
    # target directory's artifacts of a newer one, and cargo would hand those back.
    for path in src.rglob("*"):
        os.utime(path, follow_symlinks=False)
    env = dict(os.environ, CARGO_TARGET_DIR=str(target_dir))
    with open(build_log_path, "w") as build_log:
        result = subprocess.run(["cargo", "build", "--release", "-p", "ours", "--target", TARGETS[target]]
                                + (["--features", features] if features else []),
                                cwd=src, env=env, stdout=build_log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise SystemExit(f"ours: cargo build failed, see {build_log_path}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pathlib.Path(target_dir) / TARGETS[target] / "release" / "ours", dest)
    shutil.rmtree(src, ignore_errors=True)
    return dest, sha


def base_core(name):
    """`tachyon.v058` is tachyon run from its --bin: a second binary of one core in the same run."""
    return name.split(".", 1)[0]


def target_suffix(opts):
    suffix = "" if opts.ours_target == "musl" else f" ({opts.ours_target})"
    features = getattr(opts, "ours_features", "")
    return suffix + (f" +{features}" if features else "")


def resolve(names, opts):
    """Returns {name: {"path", "version", ...}} for the selected cores."""
    explicit = dict(item.split("=", 1) for item in (opts.bin or []))
    env = {}
    for item in getattr(opts, "env", None) or []:
        core, _, assignment = item.partition("=")
        if "=" not in assignment:
            raise SystemExit(f"--env {item}: expected CORE=VAR=VALUE")
        env.setdefault(core, []).append(assignment)
    for name in names:
        if name not in explicit and (name != base_core(name) or base_core(name) in
                                     ("wireguard-go", "amneziawg-go")):
            raise SystemExit(f"{name}: pass --bin {name}=PATH")
    installed = check_updates([n for n in names if n not in explicit], opts.offline,
                              opts.force_update, not opts.ask_update)
    out = {}
    for name in names:
        base = base_core(name)
        info = dict(CORES[base])
        if name in explicit:
            path = pathlib.Path(explicit[name]).resolve()
            info.update(path=str(path), version=f"custom:{path}")
        elif name in ("ours", "ours-kernel"):
            if opts.ours:
                path = pathlib.Path(opts.ours).resolve()
                info.update(path=str(path), version=f"custom:{path}")
            else:
                path, sha = build_ours(opts.ours_repo, opts.ours_ref, opts.target_dir, opts.ours_target, opts.ours_features)
                info.update(path=str(path), version=f"{opts.ours_ref}@{sha[:12]}{target_suffix(opts)}")
        elif name in ("kernel-wg", "kernel-awg"):
            tool = "wg" if name == "kernel-wg" else "awg"
            path = shutil.which(tool)
            if not path:
                raise SystemExit(f"{name}: needs `{tool}`")
            info.update(path=path, version=f"kernel {os.uname().release}")
        elif name == "baseline":
            if not opts.baseline_ref:
                raise SystemExit("baseline: pass --baseline-ref REF or --bin baseline=PATH")
            path, sha = build_ours(opts.ours_repo, opts.baseline_ref, opts.target_dir, opts.ours_target, opts.ours_features)
            info.update(path=str(path), version=f"{opts.baseline_ref}@{sha[:12]}{target_suffix(opts)}")
        else:
            info.update(installed[name])
        if not os.access(info["path"], os.X_OK):
            raise SystemExit(f"{name}: {info['path']} is not executable")
        info["sha256"] = hashlib.sha256(pathlib.Path(info["path"]).read_bytes()).hexdigest()
        info["name"] = name
        if name in env:
            info["env"] = env[name]
            info["version"] += " " + " ".join(env[name])
        out[name] = info
    return out


def add_arguments(parser):
    group = parser.add_argument_group("cores")
    group.add_argument("--ours", metavar="PATH", help="our binary; default: build --ours-ref")
    group.add_argument("--ours-ref", default="master", help="git ref of ours to build (default master)")
    group.add_argument("--ours-target", choices=list(TARGETS), default="musl",
                       help="build ours (and baseline) statically on musl (default) or dynamically on glibc")
    group.add_argument("--ours-features", default="", metavar="LIST",
                       help="extra cargo features for ours and baseline, e.g. unstable-ktls for the *.ktls cases")
    group.add_argument("--baseline-ref", help="git ref built for the `baseline` core (add it to --cores)")
    group.add_argument("--ours-repo", default=str(DEFAULT_REPO), help="ours checkout")
    group.add_argument("--target-dir", default=str(DEFAULT_TARGET_DIR), help="CARGO_TARGET_DIR for the build")
    group.add_argument("--bin", action="append", metavar="CORE=PATH", help="use this binary for a core")
    group.add_argument("--env", action="append", metavar="CORE=VAR=VALUE",
                       help="environment of a core's processes, e.g. baseline=OURS_ZEROCOPY=force")
    group.add_argument("--offline", action="store_true", help="use verified cached binaries without downloading")
    group.add_argument("--force-update", action="store_true", help="reinstall the pinned releases")
    group.add_argument("--ask-update", action="store_true",
                       help="ask before downloading each pinned release")
    group.add_argument("--yes-update", action="store_true", help=argparse.SUPPRESS)
