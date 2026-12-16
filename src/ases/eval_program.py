"""Make the launch-time ASES package available on the evaluation platform."""

import re
from collections.abc import Callable
from dataclasses import asdict
from hashlib import file_digest

from ases import eval_controller
from ases.agent_package import AgentPackage
from ases.eval_delivery import matching_binary, package_evidence
from ases.eval_platform import EvalPlatform, EvalPlatformError


class RegistrationRequired(EvalPlatformError):
    """Only a planned run may ask the platform to create its missing execution-side version."""


def missing_cli_rejection(exc: EvalPlatformError) -> bool:
    """A definitive rejection of this request, never an ambiguous POST or arbitrary 422."""
    return exc.http_status == 422 and bool(re.search(
        r"(?:执行侧|执行端|运行侧|记录中心|theseus|backend).{0,64}?(?:无|没有|缺少|缺失|不存在|未找到|找不到)\s*"
        r"cli_package(?![a-z0-9_])|\bhas no cli_package artifact\b|\bmissing_cli_package\b", str(exc), re.I))


def _sync_result(value: object) -> str:
    # Do not record the service error: it can contain an internal address, path or credentials.
    if value is True:
        return "confirmed"
    if isinstance(value, str) and re.fullmatch(r"failed(?::.*)?", value.strip(), re.I | re.S):
        if re.search(r"\b(?:401|403|413|429|507)\b|unauthorized|forbidden|no space|磁盘空间", value, re.I):
            return "failed"
        if re.search(r"(?<!\d)404(?!\d)|not found|版本.{0,20}不存在", value, re.I):
            return "missing_version"
        if value.strip().lower() == "failed":
            return "failed_unspecified"
    return "failed"


def _binary_view(state: dict, size: int) -> bool:
    """The public version endpoint projects one binary. It does not list runner artifacts."""
    listing = state["inventory"]
    return (state["implicit_kind"] and state["slot"] == "missing" and state["version_id"] is not None
            and state["hash_matches"] is True and state["size"] == size
            and listing.get("http_status") == 200 and listing.get("total") == 1
            and listing.get("current_cli") == 0 and matching_binary(state))


def _paired_version_view(state: dict, size: int) -> bool:
    """Recognize the web version projection, never an arbitrary binary-only service."""
    listing = state["inventory"]
    return (_binary_view(state, size) and state["documented"] and state["listing"]
            and state["file_field"] == "file" and state["method"] == "POST"
            and listing.get("version_view") is True and listing["other_entries"][0]["size_matches"] is True)


def _find_version(client: EvalPlatform, label: str) -> dict | None:
    rows = [row for row in client.versions() if row["label"] == label]
    if len(rows) > 1:
        raise EvalPlatformError(f"平台存在多个同名版本 {label}，无法唯一确认被测程序。", status=422)
    return rows[0] if rows else None


def inspection(client: EvalPlatform, version: dict, sha256: str, *, expected_size: int | None = None,
               cli_receipt: dict | None = None) -> dict:
    """Return only diagnostic metadata. Do not persist remote paths, headers or the schema."""
    api = client.artifact_contract()
    ident = version.get("id")
    conflict = False
    listing = {}
    slot, artifacts = package_evidence(version, listing=None if api.listing else listing, sha256=sha256)
    # Some gateways expose the inventory without documenting GET in OpenAPI.
    if api.listing or slot == "unknown" and (version.get("file_sha256") or version.get("file_size") or cli_receipt):
        rows = client.version_artifacts(str(ident or version["label"]))
        listing["http_status"] = 404 if rows is None else 200
        if isinstance(rows, dict):
            # In the platform's {version_id, label, items} response the children
            # normally have no version_id. Check the envelope before reusing them.
            wrong_id = ident is not None and rows.get("version_id") is not None and str(rows["version_id"]) != str(ident)
            wrong_label = "label" in version and rows.get("label") not in (None, version["label"])
            conflict = wrong_id or wrong_label
            if (not conflict and ident is not None and str(rows.get("version_id")) == str(ident)
                    and rows.get("label") == version.get("label") and isinstance(rows.get("items"), list)):
                listing["version_view"] = True
            rows = rows.get("artifacts", rows)
        listed, entries = package_evidence({"id": ident, "file_size": version.get("file_size"), "artifacts": rows},
                                           listing=listing, sha256=sha256)
        if listed == "unknown" or slot != "missing":
            slot = listed
        artifacts.extend(entries)
    else:
        entries = artifacts
    hashes = [item.get("sha256") or item.get("file_sha256") for item in artifacts]
    digests = [version.get("file_sha256"), *hashes]
    sizes = [item.get("bytes", item.get("file_size", item.get("size", item.get("size_bytes")))) for item in artifacts]
    size = version.get("file_size")
    if size is None:
        size = next((n for n in sizes if type(n) is int), None)
    state = {
        "version_id": ident if type(ident) is int else None, "slot": slot,
        "size": size if type(size) is int else None,
        "inventory": listing,
        "version_conflict": conflict or any(item.get("version_id") is not None and ident is not None
                                            and str(item["version_id"]) != str(ident) for item in artifacts),
        "size_conflict": any(type(n) is int and n != size for n in sizes),
        "hash_matches": all(d == sha256 for d in digests if d) if any(digests) else None,
        "cli_hash_matches": all(d == sha256 for d in hashes if d) if any(hashes) else None,
        **asdict(api),
    }
    if (expected_size is not None and slot == "present" and not state["version_conflict"]
            and not state["size_conflict"] and state["hash_matches"] is not False
            and listing.get("current_cli", 0) <= 1 and len(entries) <= 1):
        item = entries[0] if entries else {}
        if cli_receipt and not any(key in item for key in ("download", "artifact_id", "id")):
            item = cli_receipt
        try:
            checked = client.verify_cli_download(str(ident or version["label"]), item, sha256, expected_size)
        except EvalPlatformError:
            state["download_unavailable"] = True
            return state
        if checked is not None:
            state["download_matches"] = checked
            state["cli_hash_matches"] = state["hash_matches"] = checked
    return state


def _check_artifact(state: dict, label: str) -> None:
    if state["version_conflict"]:
        raise EvalPlatformError(f"版本 {label} 与产物所属版本的编号或标签不一致，未下发。", status=422)
    if state["inventory"].get("current_cli", 0) > 1:
        raise EvalPlatformError(f"版本 {label} 有多个当前 cli_package，无法确定执行器会下载哪一个，未下发。", status=422)
    if state.get("download_unavailable"):
        raise EvalPlatformError(f"无法回读版本 {label} 的 cli_package，请核对下载接口和访问权限，未下发。", status=422)
    if state.get("download_matches") is False:
        raise EvalPlatformError(f"版本 {label} 的 cli_package 下载字节数或 SHA-256 与本地不一致，未下发。", status=422)
    if (state["listing"] or "http_status" in state["inventory"]) and state["slot"] == "unknown":
        reason = "版本产物清单返回 HTTP 404" if state["inventory"]["http_status"] == 404 else "版本产物清单缺少可核实的类型"
        raise EvalPlatformError(f"{reason}，无法确认 {label} 的 cli_package，未下发。", status=422)
    if state["hash_matches"] is False or state["size_conflict"]:
        raise EvalPlatformError(f"平台版本 {label} 的 cli_package 与程序文件信息不一致，未下发。", status=422)
    if state["slot"] == "present" and matching_binary(state) and not state["cli_hash_matches"]:
        raise EvalPlatformError(f"版本 {label} 仅能确认 binary 的校验值，尚未核实 cli_package，未下发。", status=422)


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


def _controller_check(client: EvalPlatform, package: AgentPackage, audit: dict, ref: str, size: int,
                      progress: Callable[[str], None] | None, stage_pair: bool) -> str:
    # Keep Web sync evidence separate from an independent, full controller download.
    if (not _paired_version_view(audit, size) or str(audit["version_id"]) != ref
            or audit["version_id"] <= 0 or audit["size_conflict"] or audit["version_conflict"]
            or audit.get("sync_status") == "failed"
            or (audit["source"] == "upload" and audit.get("receipt_hash") is not True)):
        raise EvalPlatformError("Web 版本、文件或同步回执未通过检查，未调用控制机。", status=422)
    if stage_pair:
        return ref
    if progress:
        progress(f"正在通过控制机核验 {package.label}…")
    audit["controller_status"] = "failed"
    audit["controller_status"], = eval_controller.verify(client.base_url, [(audit["version_id"], size, package.sha256)])
    if progress:
        progress("控制机已下载核验 cli_package。")
    return ref


def ensure_version(client: EvalPlatform, package: AgentPackage, *, confirmed_ref: str | None = None,
                   progress: Callable[[str], None] | None = None, audit: dict | None = None,
                   resync_ref: str | None = None, synced_ref: str | None = None,
                   paired: bool = False, original_ref: str | None = None, server_size: int | None = None,
                   stage_pair: bool = False) -> str:
    """Return the platform version reference once the exact package is available."""
    if audit is None:
        audit = {}
    controller = eval_controller.enabled(client.base_url)
    if stage_pair and not (controller and paired):
        raise EvalPlatformError("原任务要求控制机核验，请恢复自动补包配置。", status=422)
    if server_size is not None:
        if not paired or not original_ref or resync_ref is not None:
            raise EvalPlatformError("仅允许按已核对的原版本提交。", status=409)
        size = server_size
    else:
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
    expected_ref = original_ref or resync_ref
    if expected_ref is not None and (not version or str(version.get("id")) != expected_ref):
        raise EvalPlatformError(f"原版本 {label} 的编号已变化或版本不存在，未重新上传。", status=422)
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
        state = inspection(client, version, package.sha256, expected_size=size)
        audit.update(state, source="preflight", expected_size=size)
        _check_artifact(state, label)
        projection = _binary_view(state, size)
        if controller and (original_ref is not None or state["size"] or state["hash_matches"]):
            return _controller_check(client, package, audit, ref, size, progress, stage_pair)
        if original_ref is not None:
            # The snapshot has already been uploaded. The run endpoint creates
            # the execution-side version *before* it checks for a CLI. Starting
            # with another upload can never create that missing version.
            if not paired or not _paired_version_view(state, size):
                raise EvalPlatformError(f"原版本 {label} 的编号、文件或清单无法核实，未提交。", status=422)
            audit.update(guarded_submit=True, sync_status="not_reported")
            raise RegistrationRequired("已核实原版本，请由平台检查执行侧程序。", status=422)
        if resync_ref is not None and not projection:
            raise EvalPlatformError(f"原版本 {label} 的文件记录已变化，未重新上传。", status=422)
        if projection and resync_ref is None and synced_ref == ref and confirmed_ref == ref:
            audit.update(source="reuse", theseus_sync=True, sync_status="confirmed")
            return ref
        # A previous upload may predate receipt recording. On the platform's version
        # view only, re-upload identical bytes to get a fresh synchronization receipt.
        refresh = projection and (resync_ref is not None or state["inventory"].get("version_view"))
        if not refresh and state["slot"] == "missing" and matching_binary(state) and not client.artifact_contract().selects_cli:
            raise EvalPlatformError(f"版本 {label} 已有同一份 binary，缺少 cli_package。平台未声明可用的 CLI 上传方式，"
                                    "未重复上传或下发。请平台核对单文件 CLI 的登记方式。", status=422)
        # A runner rejection invalidates cached file metadata. A fresh, unique
        # CLI with the right digest can prove the platform has repaired the slot.
        restored = state["cli_hash_matches"] and state["inventory"].get("current_cli") == 1
        reusable = state["hash_matches"] or confirmed_ref == ref and state["size"] == size
        if ((confirmed_ref != "" or restored) and reusable and state["slot"] == "present"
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
        if contract.documented and not (contract.selects_cli or contract.implicit_kind):
            audit.update(asdict(contract), source="preflight", expected_size=size)
            raise EvalPlatformError(f"版本 {label} 的上传接口未提供兼容的 cli_package 上传方式，未上传或下发。", status=422)
        receipt = client.upload_binary(ref, package.path, contract=contract)
    except FileNotFoundError:
        raise _missing_package(package) from None
    except OSError:
        raise EvalPlatformError(f"无法读取 ASES 打包文件 {package.path.name}。请检查文件权限。", status=422) from None
    audit.clear()
    audit.update(asdict(contract), source="upload", expected_size=size,
                 version_id=version.get("id") if type(version.get("id")) is int else None,
                 receipt_hash=receipt.get("sha256") == package.sha256 if receipt.get("sha256") else None)
    if "theseus_sync" in receipt:
        audit.update(theseus_sync=receipt["theseus_sync"] is True, sync_status=_sync_result(receipt["theseus_sync"]))
        if controller and receipt["theseus_sync"] == "already":
            audit["sync_status"] = "already"
    if version.get("id") and receipt.get("version_id") is not None and str(receipt["version_id"]) != ref:
        audit["version_conflict"] = True
        raise EvalPlatformError(f"上传回执中的版本编号与 {label} 不一致，未下发。", status=422)
    receipt_slot, entries = package_evidence(receipt)
    fields = {"artifact_kind", "kind", "slot", "artifact_type", contract.query, contract.form} - {""}
    kinds = [receipt[key] for key in fields if isinstance(receipt.get(key), str) and receipt[key]]
    # The generic uploader may acknowledge its binary even if the platform
    # also publishes a CLI. Only a separately verified CLI can authorize a run.
    binary_receipt = bool(kinds) and all(kind == "binary" for kind in kinds)
    if receipt_slot == "missing" or (not binary_receipt and any(kind != "cli_package" for kind in kinds)):
        audit["receipt_slot"] = "missing"
        raise EvalPlatformError(f"版本 {label} 的上传回执未登记为 cli_package，未下发。", status=422)
    audit["receipt_slot"] = "binary" if binary_receipt else "present" if kinds else receipt_slot
    if binary_receipt and contract.selects_cli:
        raise EvalPlatformError(f"版本 {label} 指定了 cli_package，上传回执却是 binary，未下发。", status=422)
    received = receipt.get("sha256")
    if received is not None and received != package.sha256:
        raise EvalPlatformError(f"平台返回的 {label} 上传校验值与本次打包不同。请联系平台管理员核对。", status=422)
    if any(entry.get("sha256", entry.get("file_sha256")) not in (None, package.sha256) for entry in entries):
        raise EvalPlatformError(f"上传回执中的 cli_package 校验值与 {label} 不一致，未下发。", status=422)
    if any(entry.get("bytes", entry.get("file_size", entry.get("size"))) not in (None, size) for entry in [receipt, *entries]):
        raise EvalPlatformError(f"平台返回的 {label} 上传字节数与本地不一致，未下发。", status=422)
    readback = _find_version(client, label)
    if not readback or (version.get("id") and str(readback.get("id")) != ref):
        raise EvalPlatformError(f"上传后无法按标签和编号回读同一版本 {label}，未下发。", status=422)
    _validate(readback, package)
    state = inspection(client, readback, package.sha256, expected_size=size,
                       cli_receipt=receipt if kinds and not binary_receipt else None)
    audit.update(state)
    _check_artifact(state, label)
    if controller:
        return _controller_check(client, package, audit, ref, size, progress, stage_pair)
    if (paired and "theseus_sync" not in audit and audit["receipt_hash"] is True
            and audit["receipt_slot"] == "unknown" and _paired_version_view(state, size)):
        # Some web responses omit the sync field, including on successful
        # uploads. Only the actual requested pair may use the run guard. Do
        # not mark the file synced or cache a successful CLI confirmation.
        audit.update(guarded_submit=True, sync_status="not_reported")
        if resync_ref is None:
            raise RegistrationRequired("上传回执未提供同步状态，请由平台检查执行侧程序。", status=422)
        return ref
    if "theseus_sync" in audit or resync_ref is not None:
        if (not _binary_view(state, size) or audit.get("receipt_hash") is not True
                or str(state["version_id"]) != ref):
            raise EvalPlatformError(f"版本 {label} 同步回执与平台文件无法交叉核实，未下发。", status=422)
        if audit.get("theseus_sync") is True:
            if progress:
                progress(f"平台已确认 {label} 同步到执行侧。")
            return ref
        if audit.get("sync_status") in ("missing_version", "failed_unspecified"):
            raise RegistrationRequired(f"版本 {label} 尚未同步到执行侧，需由平台建立版本记录。", status=422)
        raise EvalPlatformError(f"版本 {label} 同步到执行侧失败，未获得 theseus_sync=true，已停止。", status=422)
    if binary_receipt and not (state["slot"] == "present" and state["cli_hash_matches"]):
        raise EvalPlatformError(f"版本 {label} 上传回执为 binary，尚未核实同一文件的 cli_package，未下发。", status=422)
    if state["slot"] != "present":
        reason = "文件哈希匹配，但" if state["hash_matches"] else ""
        raise EvalPlatformError(f"版本 {label}（编号 {ref}）{reason}上传后仍缺少 cli_package，未下发。"
                                "请平台核对上传接口是否登记了执行器所需的 CLI 产物。", status=422)
    if (state["size"] not in (None, size) or not state["hash_matches"] and state["size"] != size):
        raise EvalPlatformError(f"上传后回读 {label} 的文件大小或校验值异常，未下发。", status=422)
    return ref
