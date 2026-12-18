"""Обнаружение локальных ускорителей и запуск совместимого сервиса эмбеддингов."""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

from . import common
from .embed_runtime import MIB, PROVIDERS, cpu_count

_AMD_BASE = "rocm/onnxruntime:rocm6.4.2_ub24.04_ort1.21_torch2.6.0"


def _probe(command):
    try:
        process = subprocess.run(command, capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return process.stdout.strip() if process.returncode == 0 else ""


def _number(text):
    return int(text.strip()) if text.strip().isdigit() else None


def _sysfs(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def gpu_metrics() -> list[dict]:
    """Не подменяем недоступные показания нулём. Память измеряется в МиБ."""
    devices = []
    output = _probe(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                     "--format=csv,noheader,nounits"])
    for row in csv.reader(output.splitlines(), skipinitialspace=True):
        if len(row) == 4:
            devices.append(dict(vendor="nvidia", name=row[0], used_mb=_number(row[1]),
                                total_mb=_number(row[2]), utilization=_number(row[3])))
    system = platform.system()
    if system == "Linux":
        for device in sorted(Path("/sys/class/drm").glob("card[0-9]*/device")):
            if not device.parent.name[4:].isdigit() or _sysfs(device / "vendor") != "0x1002":
                continue
            name = _sysfs(device / "product_name") or "AMD " + _sysfs(device / "device")
            used = _number(_sysfs(device / "mem_info_vram_used"))
            total = _number(_sysfs(device / "mem_info_vram_total"))
            devices.append(dict(vendor="amd", name=name, used_mb=used // MIB if used is not None else None,
                                total_mb=total // MIB if total is not None else None,
                                utilization=_number(_sysfs(device / "gpu_busy_percent"))))
    elif system == "Darwin" and platform.machine().lower() in ("arm64", "aarch64"):
        # Общая память Apple Silicon не является выделенной видеопамятью.
        name = _probe(["sysctl", "-n", "machdep.cpu.brand_string"]) or "Apple Silicon"
        stats = _probe(["ioreg", "-r", "-c", "AGXAccelerator", "-d", "1", "-l", "-k", "PerformanceStatistics"])
        busy = re.search(r'"Device Utilization %"\s*=\s*(\d+)', stats)
        devices.append(dict(vendor="apple", name=name, used_mb=None, total_mb=None,
                            utilization=int(busy[1]) if busy else None))
    elif system == "Windows":
        adapters = _probe(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                           "(Get-CimInstance Win32_VideoController).Name"])
        for name in adapters.splitlines():
            if "amd" in name.lower() or "radeon" in name.lower():
                devices.append(dict(vendor="amd", name=name, used_mb=None, total_mb=None, utilization=None))
    return devices


def _docker_capable(vendor):
    if vendor == "amd":
        return (platform.machine().lower() in ("amd64", "x86_64") and Path("/dev/kfd").exists()
                and Path("/dev/dri").is_dir())
    return vendor == "nvidia" and platform.machine().lower() in ("amd64", "x86_64")


def detect() -> dict:
    import psutil
    try:
        import onnxruntime as ort
        providers = ort.get_available_providers()
    except (ImportError, OSError):
        providers = []
    devices = gpu_metrics()
    native = [d["vendor"] for d in devices if PROVIDERS[d["vendor"]] in providers]
    docker = [d["vendor"] for d in devices if _docker_capable(d["vendor"])]
    ram = psutil.virtual_memory()
    usable = native or (docker if shutil.which("docker") else [])
    return {"devices": devices, "providers": providers, "native": native, "docker": docker,
            "gpu": next(iter(usable), "cpu"), "cpu_count": cpu_count(),
            "cpu_percent": psutil.cpu_percent(interval=.05), "ram_mb": ram.total // MIB,
            "available_mb": ram.available // MIB}


def embed_env(model: str, gpu: str = "auto", threads: int = 0, batch_size: int = 0,
              ram_mb: int = 0, vram_mb: int = 0) -> dict[str, str]:
    """Одинаковые параметры uvicorn в нативном процессе и в контейнере."""
    if gpu not in (*PROVIDERS, "auto"):
        raise ValueError(f"Неизвестный GPU: {gpu}")
    if min(threads, batch_size, ram_mb, vram_mb) < 0:
        raise ValueError("Лимиты ресурсов не могут быть отрицательными")
    if gpu == "auto":
        gpu = next(iter(detect()["native"]), "cpu")
    return {"GRAFIT_EMBED_MODEL": model, "GRAFIT_EMBED_GPU": gpu,
            "GRAFIT_EMBED_THREADS": str(threads), "GRAFIT_EMBED_BATCH_SIZE": str(batch_size),
            "GRAFIT_EMBED_RAM_MB": str(ram_mb), "GRAFIT_EMBED_VRAM_MB": str(vram_mb)}


def _build_files():
    package = Path(__file__).resolve().parent
    recipe = package / "Dockerfile.embed"
    if not recipe.is_file():
        recipe = package.parent / "Dockerfile.embed"
    return {"Dockerfile": recipe, "grafit/embed_server.py": package / "embed_server.py",
            "grafit/embed_runtime.py": package / "embed_runtime.py"}


def _image(config, rebuild):
    from . import cli, offline
    gpu = config["gpu"]
    image = cli.EMBED_IMAGE if gpu == "cpu" else f"grafit-embed:{gpu}"
    files = _build_files()
    digest = hashlib.sha256(json.dumps([config["model"], gpu, _AMD_BASE if gpu == "amd" else ""]).encode())
    for path in files.values():
        digest.update(path.read_bytes())
    build = digest.hexdigest()
    if not rebuild and _probe(["docker", "image", "inspect", "--format",
                              '{{index .Config.Labels "grafit.embed.build"}}', image]) == build:
        return image, build
    if offline.enabled():
        raise RuntimeError(f"Офлайн: нет подходящего локального образа {image} или запрошена пересборка")
    # Временный контекст содержит только нужные файлы, никогда не ~/.grafit или исходники проекта.
    with tempfile.TemporaryDirectory(prefix="grafit-embed-") as directory:
        for relative, source in files.items():
            target = Path(directory) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        options = ["--build-arg", f"GPU={gpu}", "--build-arg", f"EMBED_MODEL={config['model']}"]
        if gpu == "amd":
            options += ["--build-arg", f"BASE_IMAGE={_AMD_BASE}"]
        subprocess.run(["docker", "build", "-t", image, "--label", f"grafit.embed.build={build}",
                        *options, directory], check=True)
    return image, build


def _container():
    from . import cli
    fields = '{{.Config.Image}}\n{{index .Config.Labels "grafit.embed.build"}}\n{{index .Config.Labels "grafit.embed.config"}}'
    info = _probe(["docker", "container", "inspect", "--format", fields, cli.EMBED_CONTAINER])
    if not info:
        return None
    image, build, config = (info.splitlines() + ["", ""])[:3]
    if image not in (cli.EMBED_IMAGE, "grafit-embed:nvidia", "grafit-embed:amd"):
        raise RuntimeError(f"Контейнер {cli.EMBED_CONTAINER} использует сторонний образ, не трогаю")
    return build, config


def _docker_embed(config, rebuild):
    from . import cli
    env = embed_env(**config)
    existing = _container()
    image, build = _image(config, rebuild)
    label = json.dumps(config, sort_keys=True, separators=(",", ":"))
    if existing == (build, label) and not rebuild:
        subprocess.run(["docker", "start", cli.EMBED_CONTAINER], check=True)
        return
    options = []
    if config["gpu"] == "nvidia":
        options += ["--gpus", "all"]
    elif config["gpu"] == "amd":
        options += ["--device=/dev/kfd", "--device=/dev/dri", "--group-add", "video"]
    if config["threads"]:
        options += ["--cpus", str(min(config["threads"], cpu_count()))]
    if config["ram_mb"]:
        memory = f"{config['ram_mb']}m"
        options += ["--memory", memory, "--memory-swap", memory]
    for key, value in env.items():
        options += ["-e", f"{key}={value}"]
    if existing:
        subprocess.run(["docker", "rm", "-f", cli.EMBED_CONTAINER], check=True)
    subprocess.run(["docker", "run", "--pull=never", "-d", "--name", cli.EMBED_CONTAINER,
                    "--restart", "unless-stopped", "-p", f"127.0.0.1:{cli.EMBED_PORT}:8080",
                    "-v", "grafit-embed-cache:/root/.cache/fastembed", "--label",
                    f"grafit.embed.config={label}", *options, image], check=True)


def up_embed(model, rebuild, gpu, args):
    from . import cli
    limits = {key: getattr(args, key, 0) for key in ("threads", "batch_size", "ram_mb", "vram_mb")}
    if min(limits.values()) < 0:
        raise SystemExit("Лимиты ресурсов не могут быть отрицательными")
    vendor = "cpu"
    if gpu != "cpu":
        info = detect()
        apple = ("apple" in info["native"] and not limits["vram_mb"] and
                 all(importlib.util.find_spec(mod) for mod in ("fastapi", "uvicorn", "psutil")))
        candidates = (["apple"] if apple else []) + info["docker"]
        if gpu == "auto":
            vendor = next(iter(candidates), "cpu")
        elif gpu in candidates:
            vendor = gpu
        else:
            print(f"{gpu} недоступен с этими ограничениями, используется CPU", file=sys.stderr)
    if platform.system() == "Darwin":
        from . import native
        if vendor == "apple":
            if _container():
                subprocess.run(["docker", "stop", cli.EMBED_CONTAINER], check=True)
            try:
                native.start_embed(embed_env(model, vendor, **limits), rebuild=rebuild)
            except RuntimeError as exc:
                if gpu != "auto":
                    raise
                print(f"CoreML не запущен ({exc}), используется CPU", file=sys.stderr)
                vendor = "cpu"
            else:
                print(f"grafit-embed: запрошен CoreML, модель {model}; провайдер: http://127.0.0.1:{cli.EMBED_PORT}/health")
                return
        native.stop_embed()
    config = dict(model=model, gpu=vendor, **limits)
    try:
        _docker_embed(config, rebuild)
    except (subprocess.CalledProcessError, RuntimeError) as exc:
        if gpu != "auto" or vendor == "cpu":
            raise SystemExit(f"Запуск grafit-embed не удался: {exc}") from exc
        print(f"Не удалось запустить {vendor} ({exc}), используется CPU", file=sys.stderr)
        config["gpu"] = "cpu"
        _docker_embed(config, rebuild)
    url = f"http://127.0.0.1:{cli.EMBED_PORT}"
    common.update_config(embed_url=url)
    print(f"grafit-embed: {url}, модель {model}, запрошен {config['gpu']}; активный провайдер: {url}/health")


def register(sub):
    from . import vector_bench
    hardware = sub.add_parser("hardware", help="Устройства, память и доступные провайдеры ONNX Runtime")
    hardware.set_defaults(fn=lambda args: print(json.dumps(detect(), ensure_ascii=False, indent=2)))
    vector_bench.register(sub)
