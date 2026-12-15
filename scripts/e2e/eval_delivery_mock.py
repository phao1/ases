"""Loopback fixture for a version service that stores only binary until repaired."""

import re
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path

from ases.eval_mock import MockEvalPlatform


class VersionService(MockEvalPlatform):
    def _get(self, path: str, query: dict[str, list[str]], *, empty: bool) -> tuple[int, object]:
        if match := re.fullmatch(r"/api/versions/(\d+)/artifacts", path):
            version = self._version(match[1])
            if not version or not version.get("file_sha256"):
                return 200, {"items": []}
            items = [{"kind": "binary", "size": version["file_size"], "sha256": version["file_sha256"]}]
            stage = Path(sys.argv[1]).read_text(encoding="ascii")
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
    platform = VersionService(faults="no-versions,file-only")
    with ThreadingHTTPServer(("127.0.0.1", 0), platform.handler()) as server:
        print(f"http://127.0.0.1:{server.server_port}/eval", flush=True)
        server.serve_forever()
