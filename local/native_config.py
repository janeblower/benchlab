"""The configuration a benchmarked binary runs."""
import json
import subprocess


def ours(binary):
    """sing-box has a `version` command; ours has none."""
    done = subprocess.run([str(binary), 'version'], capture_output=True, text=True)
    return not (done.returncode == 0 and done.stdout.startswith('sing-box version'))


def write(binary, path, sing_box, native):
    """Writes the configuration in the form `binary` reads, ours as `<path>.yaml` (flow syntax)
    and sing-box as `<path>.json`; returns the file."""
    path = path.with_suffix('.yaml' if ours(binary) else '.json')
    path.write_text(json.dumps(native if path.suffix == '.yaml' else sing_box, indent=2) + '\n')
    return path
