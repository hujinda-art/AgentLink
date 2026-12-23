"""Reload one OpenCode location so config/plugin changes take effect.

OpenCode Desktop keeps the same background service while its window is open.
This helper uses the registered loopback endpoint instead of starting a second
server, then prints the Tree plugin state for the selected directory.
"""

from __future__ import annotations

import argparse
import json
import os
import time

from tree_node_opencode.opencode_api import OpenCodeClient, discover_service


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=os.getcwd())
    parser.add_argument("--service-file", default="")
    args = parser.parse_args(argv)
    service = discover_service(args.service_file or None)
    if not service:
        raise SystemExit("没有找到 OpenCode 本机服务登记")
    client = OpenCodeClient.from_service(service)
    client.request("POST", "/api/location/reload", {}, location=args.workspace)
    tree = None
    for _ in range(20):
        time.sleep(0.25)
        plugins = client.request("GET", "/api/plugin", location=args.workspace).get("data", [])
        tree = next((item for item in plugins if item.get("id") == "tree-opencode-node"), None)
        if tree is not None:
            break
    print(json.dumps({"workspace": args.workspace, "tree_plugin": tree}, ensure_ascii=False, indent=2))
    if tree is None or tree.get("state", {}).get("status") != "active":
        raise SystemExit(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
