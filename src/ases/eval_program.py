"""Make the launch-time ASES package available on the evaluation platform."""

from collections.abc import Callable
from dataclasses import asdict
from hashlib import file_digest

from ases.agent_package import AgentPackage
from ases.eval_delivery import package_evidence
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
    listing = {}
    slot, artifacts = package_evidence(version, listing=None if api.listing else listing, sha256=sha256)
    if api.listing:
        rows = client.version_artifacts(str(ident or version["label"]))
        listing["http_status"] = 404 if rows is None else 200
        listed, entries = package_evidence({"id": ident, "file_size": version.get("file_size"), "artifacts": rows},
                                           listing=listing, sha256=sha256)
        if listed == "unknown" or slot != "missing":
            slot = listed
        artifacts.extend(entries)
    hashes = [item.get("sha256") or item.get("file_sha256") for item in artifacts]
    digests = [version.get("file_sha256"), *hashes]
    sizes = [item.get("bytes", item.get("file_size", item.get("size"))) for item in artifacts]
    size = version.get("file_size")
    if size is None:
        size = next((n for n in sizes if type(n) is int), None)
    return {"version_id": ident if type(ident) is int else None, "slot": slot,
            "size": size if type(size) is int else None,
            "inventory": listing,
            "version_conflict": any(item.get("version_id") is not None and ident is not None
                                    and str(item["version_id"]) != str(ident) for item in artifacts),
            "size_conflict": any(type(n) is int and n != size for n in sizes),
            "hash_matches": all(d == sha256 for d in digests if d) if any(digests) else None,
            "cli_hash_matches": all(d == sha256 for d in hashes if d) if any(hashes) else None,
            **asdict(api)}


def _check_artifact(state: dict, label: str) -> None:
    if state["version_conflict"]:
        raise EvalPlatformError(f"版本 {label} 与 cli_package 所属版本编号不一致，未下发。", status=422)
    if state["listing"] and state["slot"] == "unknown":
        reason = "版本产物清单返回 HTTP 404" if state["inventory"]["http_status"] == 404 else "版本产物清单缺少可核实的类型"
        raise EvalPlatformError(f"{reason}，无法确认 {label} 的 cli_package，未下发。", status=422)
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
    if audit is None:
        audit = {}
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
        audit.update(state, source="preflight", expected_size=size)
        _check_artifact(state, label)
        # An empty reference records a runner-side rejection. A matching file hash alone
        # must not permit reuse after a runner explicitly failed to fetch this package.
        reusable = state["hash_matches"] or confirmed_ref == ref and state["size"] == size
        if (confirmed_ref != "" and reusable and state["slot"] != "missing"
                and state["size"] in (None, size)):
            audit["source"] = "reuse"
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
        contract = client.artifact_contract()
        receipt = client.upload_binary(ref, package.path, contract=contract)
    except FileNotFoundError:
        raise _missing_package(package) from None
    except OSError:
        raise EvalPlatformError(f"无法读取 ASES 打包文件 {package.path.name}。请检查文件权限。", status=422) from None
    audit.clear()
    audit.update(asdict(contract), source="upload", expected_size=size,
                 version_id=version.get("id") if type(version.get("id")) is int else None,
                 receipt_hash=receipt.get("sha256") == package.sha256 if receipt.get("sha256") else None)
    if version.get("id") and receipt.get("version_id") is not None and str(receipt["version_id"]) != ref:
        audit["version_conflict"] = True
        raise EvalPlatformError(f"上传回执中的版本编号与 {label} 不一致，未下发。", status=422)
    receipt_slot, entries = package_evidence(receipt)
    fields = {"artifact_kind", "kind", "slot", "artifact_type", contract.query, contract.form} - {""}
    kinds = [receipt[key] for key in fields if isinstance(receipt.get(key), str) and receipt[key]]
    if receipt_slot == "missing" or any(kind != "cli_package" for kind in kinds):
        audit["receipt_slot"] = "missing"
        raise EvalPlatformError(f"版本 {label} 的上传回执未登记为 cli_package，未下发。", status=422)
    audit["receipt_slot"] = "present" if kinds else receipt_slot
    received = receipt.get("sha256")
    if received is not None and received != package.sha256:
        raise EvalPlatformError(f"平台返回的 {label} 上传校验值与本次打包不同。请联系平台管理员核对。", status=422)
    if any(entry.get("sha256", entry.get("file_sha256")) not in (None, package.sha256) for entry in entries):
        raise EvalPlatformError(f"上传回执中的 cli_package 校验值与 {label} 不一致，未下发。", status=422)
    if any(entry.get("bytes", entry.get("file_size")) not in (None, size) for entry in [receipt, *entries]):
        raise EvalPlatformError(f"平台返回的 {label} 上传字节数与本地不一致，未下发。", status=422)
    readback = _find_version(client, label)
    if not readback or (version.get("id") and str(readback.get("id")) != ref):
        raise EvalPlatformError(f"上传后无法按标签和编号回读同一版本 {label}，未下发。", status=422)
    _validate(readback, package)
    state = inspection(client, readback, package.sha256)
    audit.update(state)
    _check_artifact(state, label)
    if state["slot"] == "missing":
        reason = "文件哈希匹配，但" if state["hash_matches"] else ""
        raise EvalPlatformError(f"版本 {label}（编号 {ref}）{reason}上传后仍缺少 cli_package，未下发。"
                                "请平台核对上传接口是否登记了执行器所需的 CLI 产物。", status=422)
    if (state["size"] not in (None, size) or not state["hash_matches"] and state["size"] != size):
        raise EvalPlatformError(f"上传后回读 {label} 的文件大小或校验值异常，未下发。", status=422)
    return ref
