#!/usr/bin/env python3
"""Install or update the shared Skill from PyPI, npm, or GitHub Releases."""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any


REPOSITORY = "Keye3Tuido/lucid-workflow"
RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
ASSET_NAME = "lucid-workflow.skill"
MAX_PACKAGE_BYTES = 20 * 1024 * 1024


def parse_version(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", value.strip())
    if not match:
        raise ValueError(f"版本必须是 v?X.Y.Z: {value!r}")
    return tuple(int(part) for part in match.groups())


def installed_version(installed_root: Path) -> str:
    path = installed_root / "VERSION"
    if not path.is_file():
        return "0.0.0"
    return path.read_text(encoding="utf-8").strip()


def fetch_latest_release(api_url: str = RELEASE_API) -> dict[str, Any]:
    request = urllib.request.Request(api_url, headers={"User-Agent": "lucid-workflow-update"})
    with urllib.request.urlopen(request, timeout=30) as response:
        release = json.load(response)
    if not isinstance(release, dict) or not release.get("tag_name"):
        raise ValueError("最新 release 缺少 tag_name")
    assets = release.get("assets", [])
    asset = next((item for item in assets if item.get("name") == ASSET_NAME), None)
    if not asset:
        raise ValueError(f"最新 release 缺少资产 {ASSET_NAME}")
    url = asset.get("browser_download_url", "")
    expected_prefix = f"https://github.com/{REPOSITORY}/releases/download/"
    if not url.startswith(expected_prefix):
        raise ValueError("发布资产地址不属于预期仓库")
    return {
        "version": release["tag_name"],
        "asset_url": url,
        "release_url": release.get("html_url") or f"https://github.com/{REPOSITORY}/releases/latest",
    }


def inspect_update(installed_root: Path, release: dict[str, Any]) -> dict[str, Any]:
    current = installed_version(installed_root)
    latest = release["version"]
    parse_version(current)
    parse_version(latest)
    return {
        "current": current,
        "latest": latest,
        "update_available": parse_version(latest) > parse_version(current),
        "release_url": release["release_url"],
        "asset_url": release["asset_url"],
    }


def registry_release(source: str) -> dict[str, str]:
    if source == "github":
        return fetch_latest_release()
    api = ("https://pypi.org/pypi/lucid-workflow/json" if source == "pypi"
           else "https://registry.npmjs.org/lucid-workflow-mcp")
    with urllib.request.urlopen(api, timeout=10) as response:
        data = json.load(response)
    if source == "pypi":
        owners = (role["user"].casefold() for role in data["ownership"]["roles"] if role["role"] == "Owner")
        if "keye3tuido" not in owners:
            raise ValueError("PyPI 项目所有者不匹配")
        version = data["info"]["version"]
        filename = f"lucid_workflow-{version}-py3-none-any.whl"
        artifact = next((f for f in data["urls"] if f["filename"] == filename and not f.get("yanked")), None)
        if artifact is None:
            raise ValueError("缺少通用 wheel")
        url = artifact["url"]
        digest = artifact["digests"]["sha256"]
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or not url.startswith("https://files.pythonhosted.org/packages/"):
            raise ValueError("无效的 PyPI 下载信息")
    else:
        if not any(account["name"] == "keye3tuido" for account in data["maintainers"]):
            raise ValueError("npm 项目维护者不匹配")
        version = data["dist-tags"]["latest"]
        data = data["versions"][version]
        url = data["dist"]["tarball"]
        integrity = data["dist"]["integrity"]
        if not integrity.startswith("sha512-") or url != f"https://registry.npmjs.org/lucid-workflow-mcp/-/lucid-workflow-mcp-{version}.tgz":
            raise ValueError("无效的 npm 下载信息")
        digest = base64.b64decode(integrity[7:], validate=True).hex()
        if len(digest) != 128:
            raise ValueError("无效的 npm SHA-512")
    parse_version(version)
    return {"version": version, "asset_url": url, "release_url": api, "digest": digest}


def download_package(url: str, directory: Path) -> Path:
    allowed = (f"https://github.com/{REPOSITORY}/releases/download/",
               "https://files.pythonhosted.org/packages/", "https://registry.npmjs.org/lucid-workflow-mcp/-/")
    if not url.startswith(allowed):
        raise ValueError("拒绝非预期仓库的下载地址")
    with urllib.request.urlopen(url, timeout=30) as response:
        content = response.read(MAX_PACKAGE_BYTES + 1)
    if len(content) > MAX_PACKAGE_BYTES:
        raise ValueError("发布资产超过 20 MB 限制")
    package = directory / "download"
    package.write_bytes(content)
    return package


def skill_from_artifact(source: str, artifact: Path, digest: str) -> Path:
    if source == "github":
        return artifact
    algorithm = "sha256" if source == "pypi" else "sha512"
    if hashlib.new(algorithm, artifact.read_bytes()).hexdigest() != digest:
        raise ValueError(f"{source} 下载摘要不匹配")
    if source == "pypi":
        with zipfile.ZipFile(artifact) as archive:
            member = archive.getinfo("lucid_workflow_payload/" + ASSET_NAME)
            if member.file_size > MAX_PACKAGE_BYTES:
                raise ValueError("Skill 过大")
            content = archive.read(member)
    else:
        with tarfile.open(artifact, "r:gz") as archive:
            member = archive.getmember("package/dist/" + ASSET_NAME)
            if not member.isfile() or member.size > MAX_PACKAGE_BYTES:
                raise ValueError("无效的 Skill 文件")
            content = archive.extractfile(member).read()
    package = artifact.with_name(ASSET_NAME)
    package.write_bytes(content)
    return package


def validate_package(package: Path, expected_version: str) -> None:
    if not zipfile.is_zipfile(package):
        raise ValueError("发布资产不是合法 ZIP 包")
    with zipfile.ZipFile(package) as archive:
        names = archive.namelist()
        if sum(info.file_size for info in archive.infolist()) > MAX_PACKAGE_BYTES:
            raise ValueError("Skill 解压后超过 20 MB")
        for info in archive.infolist():
            path = PurePosixPath(info.filename)
            if "\\" in info.filename or ":" in info.filename or path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "lucid-workflow":
                raise ValueError(f"压缩包包含不安全路径: {info.filename}")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("压缩包不得包含符号链接")
        for required in (
            "lucid-workflow/SKILL.md", "lucid-workflow/VERSION",
            "lucid-workflow/scripts/coordination/install_mcp.py",
            "lucid-workflow/scripts/coordination/requirements.txt",
            "lucid-workflow/scripts/install.py",
        ):
            if required not in names:
                raise ValueError(f"压缩包缺少 {required}")
        if archive.testzip() is not None:
            raise ValueError("Skill 文件完整性校验失败")
        version = archive.read("lucid-workflow/VERSION").decode("utf-8").strip()
        if parse_version(version) != parse_version(expected_version):
            raise ValueError(f"包版本 {version} 与 release {expected_version} 不一致")


def apply_package(package: Path, installed_root: Path, expected_version: str) -> dict[str, Any]:
    validate_package(package, expected_version)
    installed_root.parent.mkdir(parents=True, exist_ok=True)
    if installed_root.is_symlink():
        raise ValueError("共享 Skill 根目录不得是符号链接")
    temporary = Path(tempfile.mkdtemp(prefix=".lucid-workflow-update-", dir=installed_root.parent))
    backup = None
    try:
        with zipfile.ZipFile(package) as archive:
            archive.extractall(temporary)
        source = temporary / "lucid-workflow"
        if installed_root.exists():
            backup = installed_root.parent / f".lucid-workflow.backup-{uuid.uuid4().hex}"
            os.replace(installed_root, backup)
        try:
            os.replace(source, installed_root)
        except Exception:
            if backup and backup.exists() and not installed_root.exists():
                os.replace(backup, installed_root)
            raise
        return {
            "updated": True,
            "version": installed_version(installed_root),
            "backup": str(backup) if backup else None,
        }
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def prepare_update(root: Path, action: str, directory: Path) -> tuple[dict[str, Any], Path | None]:
    """Resolve and validate an update without modifying the installed copy."""
    errors = []
    for source in ("pypi", "npm", "github"):
        try:
            release = registry_release(source)
            status = {**inspect_update(root, release), "source": source}
            if action == "check" or not status["update_available"]:
                return status, None
            artifact = download_package(release["asset_url"], directory)
            package = skill_from_artifact(source, artifact, release.get("digest", ""))
            validate_package(package, release["version"])
        except (OSError, ValueError, TypeError, AttributeError, KeyError, EOFError,
                http.client.HTTPException, tarfile.TarError, zipfile.BadZipFile) as exc:
            errors.append(f"{source}: {exc}")
            continue
        return status, package
    raise ValueError("；".join(errors))


def resolve_update(root: Path, action: str, directory: Path) -> dict[str, Any]:
    status, package = prepare_update(root, action, directory)
    if package is None:
        return status
    return {**status, **apply_package(package, root, status["latest"])}


def packaged_main() -> int:
    bundle = Path(__file__).resolve().parents[1] / "lucid_workflow_payload" / ASSET_NAME
    return main(bundle)


def main(default_bundle: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "check", "apply", "update"))
    parser.add_argument("--installed-root", type=Path, default=Path("~/.agents/skills/lucid-workflow"))
    parser.add_argument("--bundle", type=Path, default=default_bundle, help=argparse.SUPPRESS)
    parser.add_argument("--enable-development", action="store_true",
                        help="安装时允许 Codex 和 Claude Code 调用 Lucid 开发写入工具并配置交付提醒")
    arguments = parser.parse_args()
    if arguments.enable_development and arguments.action != "install":
        parser.error("--enable-development 仅适用于 install")
    try:
        root = Path(os.path.abspath(arguments.installed_root.expanduser()))
        if root.is_symlink():
            raise ValueError("共享 Skill 根目录不得是符号链接")
        if arguments.action in ("install", "update") and root != Path.home() / ".agents/skills/lucid-workflow":
            raise ValueError("install 和 update 使用宿主共享目录")
        if arguments.action == "install" and arguments.bundle:
            with zipfile.ZipFile(arguments.bundle) as archive:
                version = archive.read("lucid-workflow/VERSION").decode().strip()
            if parse_version(version) > parse_version(installed_version(root)):
                apply_package(arguments.bundle, root, version)
            status = {"source": "bundle", "version": installed_version(root)}
        else:
            with tempfile.TemporaryDirectory(prefix="lucid-workflow-download-") as directory:
                status = resolve_update(root, arguments.action, Path(directory))
        if arguments.action in ("install", "update"):
            installer = root / "scripts" / "coordination" / "install_mcp.py"
            subprocess.run([sys.executable, "-B", str(installer), *(["--enable-development"] if arguments.enable_development else [])], check=True)
        print(json.dumps(status, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
