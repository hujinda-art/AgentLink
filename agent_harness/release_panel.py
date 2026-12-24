"""Add navigation to an installed AgentLink host for this process only."""
import os
from pathlib import Path
import sys

from .panel_switch import ENDPOINT, panel_file, serve_switch, start_from_panel, restart_if_requested
from .process_control import controlled_handler


def main():
    os.chdir(os.environ["AGENTLINK_HOME"])
    from agentlink.host import server

    original = server.make_handler
    directory = Path(server.__file__).with_name("panel")
    release_root = os.environ["TREE_RELEASE_ROOT"]
    control = None

    def make_handler(harness):
        class PanelHandler(original(harness)):
            def panel_post(self, path, data):
                if path == ENDPOINT:
                    return start_from_panel(self, data, release_root=release_root)
                return super().panel_post(path, data)

            def panel_get(self, url):
                self.panel_guard()
                if serve_switch(self, url.path, release_root=release_root):
                    return
                asset = server.PANEL_FILES.get(url.path)
                if asset and asset[1] == "text/html" and "/tree-panel/instances.js" not in server.PANEL_FILES:
                    return panel_file(self, directory, *asset)
                return super().panel_get(url)

        nonlocal control
        handler = PanelHandler if hasattr(PanelHandler, "lifecycle") else controlled_handler(PanelHandler, harness.store.path)
        control = handler.lifecycle
        return handler

    # Keep AgentLink's host, startup locks, runtime record and stop protocol intact.
    server.make_handler = make_handler
    try:
        options = {"external_control": True} if hasattr(server, "controlled_handler") else {}
        server.main(requested=int(sys.argv[1]), **options)
    finally:
        server.make_handler = original
    restart_if_requested(control, release_root)


if __name__ == "__main__":
    main()
