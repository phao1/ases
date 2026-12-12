"""Make the launch-time ASES package available on the evaluation platform."""

from collections.abc import Callable
from hashlib import file_digest

from ases.agent_package import AgentPackage
from ases.eval_delivery import package_slot
from ases.eval_platform import EvalPlatform, EvalPlatformError


def _find_version(client: EvalPlatform, label: str) -> dict | None:
    rows = [row for row in client.versions() if row["label"] == label]
    if len(rows) > 1:
        raise EvalPlatformError(f"平台存在多个同名版本 {label}，无法唯一确认被测程序。", status=422)
    return rows[0] if rows else None


def inspection(client: EvalPlatform, version: dict, sha256: str) -> dict:
    """Return only diagnostic metadata. Do not persist remote paths, headers or the schema."""
    api = client.artifact_contract()
    ident = version.get("id")
    slot = package_slot(version)
    if api.listing:
        rows = client.version_artifacts(str(ident or version["label"]))
        slot = package_slot({"artifacts": rows})
        if slot == "unknown":
            raise EvalPlatformError("平台返回的版本产物清单不含可核实的类型，无法确认 cli_package。", status=422)
    else:
        rows = version.get("artifacts")
    artifacts = []
    if isinstance(rows, list):
        artifacts = [row for row in rows if isinstance(row, dict) and not row.get("historical")
                     and row.get("kind", row.get("artifact_kind")) == "cli_package"]
    if isinstance(rows, dict) and isinstance(rows.get("cli_package"), dict):
        artifacts.append(rows["cli_package"])
    if isinstance(version.get("cli_package"), dict):
        artifacts.append(version["cli_package"])
    digests = [version.get("file_sha256"), *(item.get("sha256") or item.get("file_sha256") for item in artifacts)]
    sizes = [item.get("bytes", item.get("file_size")) for item in artifacts]
    size = version.get("file_size")
    if size is None:
        size = next((n for n in sizes if type(n) is int), None)
    return {"version_id": ident if type(ident) is int else None, "slot": slot,
            "size": size if type(size) is int else None,
            "size_conflict": any(type(n) is int and n != size for n in sizes),
            "hash_matches": all(d == sha256 for d in digests if d) if any(digests) else None,
            "documented": api.documented, "listing": api.listing, "query": api.query, "form": api.form}


def _check_artifact(state: dict, label: str) -> None:
    if state["hash_matches"] is False or state["size_conflict"]:
        raise EvalPlatformError(f"平台版本 {label} 的 cli_package 与程序文件信息不一致，未下发。", status=422)


def inspect_label(client: EvalPlatform, label: str, sha256: str) -> dict:
    """Read-only follow-up, also available when the original upload predates auditing."""
    try:
        version = _find_version(client, label)
        return inspection(client, version, sha256) if version else {"error": "version_not_found"}
    except EvalPlatformError:
        return {"error": "readback_unavailable"}


def _validate(version: dict, package: AgentPackage) -> None:
    label = package.label
    if version.get("label", label) != label:
        raise EvalPlatformError(f"平台登记的版本标签与 {label} 不一致。", status=422)
    if version.get("file_sha256") and version["file_sha256"] != package.sha256:
        raise EvalPlatformError(f"平台版本 {label} 的校验值与本次打包不同。请联系平台管理员核对。", status=422)
    engine = version.get("engine")
    if isinstance(engine, str) and engine and engine.lower() != "opencode":
        raise EvalPlatformError(f"平台版本 {label} 的智能体类型与 ASES 不匹配。请联系平台管理员核对。", status=422)


def _missing_package(package: AgentPackage) -> EvalPlatformError:
    return EvalPlatformError(f"找不到 ASES 打包文件 {package.path.name}。请重新下发评测。", status=422)


def ensure_version(client: EvalPlatform, package: AgentPackage, *, confirmed_ref: str | None = None,
                   progress: Callable[[str], None] | None = None, audit: dict | None = None) -> str:
    """Return the platform version reference once the exact package is available."""
    if not package.path.is_file():
        raise _missing_package(package)
    try:
        size = package.path.stat().st_size
    except OSError:
        raise _missing_package(package) from None
    label = package.label
    if progress:
        progress(f"正在查找平台版本 {label}…")
    version = _find_version(client, label)
    created = False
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
            created = True

    ref = str(version.get("id") or label)
    _validate(version, package)
    if not created:
        state = inspection(client, version, package.sha256)
        _check_artifact(state, label)
        # An empty reference records a runner-side rejection. A matching file hash alone
        # must not permit reuse after a runner explicitly failed to fetch this package.
        reusable = state["hash_matches"] or confirmed_ref == ref and state["size"] == size
        if (confirmed_ref != "" and reusable and state["slot"] != "missing"
                and state["size"] in (None, size)):
            if audit is not None:
                audit.update(state, source="reuse", expected_size=size)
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
        receipt = client.upload_binary(ref, package.path, contract=client.artifact_contract())
    except FileNotFoundError:
        raise _missing_package(package) from None
    except OSError:
        raise EvalPlatformError(f"无法读取 ASES 打包文件 {package.path.name}。请检查文件权限。", status=422) from None
    received = receipt.get("sha256")
    if received is not None and received != package.sha256:
        raise EvalPlatformError(f"平台返回的 {label} 上传校验值与本次打包不同。请联系平台管理员核对。", status=422)
    if receipt.get("bytes") not in (None, size):
        raise EvalPlatformError(f"平台返回的 {label} 上传字节数与本地不一致，未下发。", status=422)
    readback = _find_version(client, label)
    if not readback or (version.get("id") and str(readback.get("id")) != ref):
        raise EvalPlatformError(f"上传后无法按标签和编号回读同一版本 {label}，未下发。", status=422)
    _validate(readback, package)
    state = inspection(client, readback, package.sha256)
    _check_artifact(state, label)
    if state["slot"] == "missing" or package_slot(receipt) == "missing":
        raise EvalPlatformError(f"版本 {label}（编号 {ref}）上传后仍缺少 cli_package，未下发。"
                                "请平台检查上传和执行器使用的产物类型是否一致。", status=422)
    if (state["size"] not in (None, size) or not state["hash_matches"] and state["size"] != size):
        raise EvalPlatformError(f"上传后回读 {label} 的文件大小或校验值异常，未下发。", status=422)
    if audit is not None:
        audit.update(state, source="upload", expected_size=size, receipt_hash=received == package.sha256)
    return ref
