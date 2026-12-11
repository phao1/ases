"""Make the launch-time ASES package available on the evaluation platform."""

from collections.abc import Callable
from hashlib import file_digest

from ases.agent_package import AgentPackage
from ases.eval_platform import EvalPlatform, EvalPlatformError


def _find_version(client: EvalPlatform, label: str) -> dict | None:
    return next((row for row in client.versions() if row["label"] == label), None)


def _missing_package(package: AgentPackage) -> EvalPlatformError:
    return EvalPlatformError(f"找不到 ASES 打包文件 {package.path.name}。请重新下发评测。", status=422)


def ensure_version(client: EvalPlatform, package: AgentPackage, *, confirmed_ref: str | None = None,
                   progress: Callable[[str], None] | None = None) -> str:
    """Return the platform version reference once the exact package is available."""
    if not package.path.is_file():
        raise _missing_package(package)
    label = package.label
    if progress:
        progress(f"正在查找平台版本 {label}…")
    version = _find_version(client, label)
    if version is None:
        if progress:
            progress(f"正在登记版本 {label}…")
        try:
            version = client.register_version(label, "opencode")
        except EvalPlatformError as exc:
            if exc.status != 409 or (version := _find_version(client, label)) is None:
                raise
        else:
            confirmed_ref = None

    ref = str(version.get("id") or label)
    reported = version.get("file_sha256")
    if reported and reported != package.sha256:
        raise EvalPlatformError(f"平台版本 {label} 的校验值与本次打包不同。请联系平台管理员核对。", status=422)
    engine = version.get("engine")
    if isinstance(engine, str) and engine and engine.lower() != "opencode":
        raise EvalPlatformError(f"平台版本 {label} 的智能体类型与 ASES 不匹配。请联系平台管理员核对。", status=422)
    if reported == package.sha256 or confirmed_ref == ref:
        if progress:
            progress(f"平台已有 {label}，可以直接评测。")
        return ref

    if progress:
        progress(f"正在上传 {label}…")
    try:
        with package.path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        if digest != package.sha256:
            raise EvalPlatformError(f"ASES 打包文件 {package.path.name} 已变更。请重新下发评测。", status=422)
        receipt = client.upload_binary(ref, package.path)
    except FileNotFoundError:
        raise _missing_package(package) from None
    except OSError:
        raise EvalPlatformError(f"无法读取 ASES 打包文件 {package.path.name}。请检查文件权限。", status=422) from None
    received = receipt.get("sha256")
    if received is not None and received != package.sha256:
        raise EvalPlatformError(f"平台返回的 {label} 上传校验值与本次打包不同。请联系平台管理员核对。", status=422)
    return ref
