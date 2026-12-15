"""Loopback fixture for a version service that stores only binary until repaired."""

import re
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO

from ases.eval_mock import MockEvalPlatform


class VersionService(MockEvalPlatform):
    def __init__(self) -> None:
        super().__init__(faults="no-versions,file-only", speed=2)
        self.registered: set[str] = set()
        self.synced: set[str] = set()

    def _upload(self, ref: str, stream: BinaryIO, length: int, content_type: str) -> tuple[int, dict]:
        status, result = super()._upload(ref, stream, length, content_type)
        if Path(sys.argv[1]).read_text(encoding="ascii") == "auto":
            label = self._version(ref)["label"]
            if label in self.registered:
                self.synced.add(label)
                # One upload omits the optional sync field even on success.
                if self._version(ref)["id"] == 2:
                    result["theseus_sync"] = True
            else:
                result["theseus_sync"] = "failed: 404 version not found"
        return status, result

    def _submit(self, data: dict) -> tuple[int, dict]:
        if Path(sys.argv[1]).read_text(encoding="ascii") == "broken":
            return 422, {"detail": "该版本在执行侧无 cli_package artifact"}
        if Path(sys.argv[1]).read_text(encoding="ascii") == "auto":
            self.registered.add(data["version"])
            if data["version"] not in self.synced:
                return 422, {"detail": "该版本在执行侧无 cli_package artifact"}
        return super()._submit(data)

    def _get(self, path: str, query: dict[str, list[str]], *, empty: bool) -> tuple[int, object]:
        if match := re.fullmatch(r"/api/versions/(\d+)/artifacts", path):
            version = self._version(match[1])
            if not version or not version.get("file_sha256"):
                return 200, {"items": []}
            items = [{"kind": "binary", "size": version["file_size"], "sha256": version["file_sha256"]}]
            stage = Path(sys.argv[1]).read_text(encoding="ascii")
            if stage == "none":
                # Simulate the old client recording an unqualified binary list.
                return 200, {"items": items}
            cli = {**items[0], "kind": "cli_package"}
            if stage == "invalid":
                if version["id"] == 1:
                    items.append({**cli, "sha256": "0" * 64})
                else:
                    items.extend([cli, cli])
            elif stage == "both" or stage == "first" and version["id"] == 1:
                items.append(cli)
            return 200, {"version_id": version["id"], "label": version["label"], "items": items}
        return super()._get(path, query, empty=empty)


if __name__ == "__main__":
    platform = VersionService()
    with ThreadingHTTPServer(("127.0.0.1", 0), platform.handler()) as server:
        print(f"http://127.0.0.1:{server.server_port}/eval", flush=True)
        server.serve_forever()
