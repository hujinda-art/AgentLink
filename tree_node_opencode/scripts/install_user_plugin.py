"""Install the Tree adapter across local OpenCode projects."""

import os
from pathlib import Path

from tree_node_opencode.state import StateStore


def main():
    project = Path(__file__).resolve().parents[2]
    config_home = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
    user_store = StateStore(config_home / "opencode.json")
    project_store = StateStore(project / "opencode.json")
    user = user_store.load()
    local = project_store.load()
    # OpenCode merges plugin arrays. Move the old project entry to user scope
    # so the original session keeps a single poller.
    entry = (project / "tree_node_opencode" / "plugin").as_uri()
    legacy_entry = "./tree_node_opencode/plugin"
    options = {}
    for config in (local, user):
        plugins = config.get("plugins", [])
        if not isinstance(plugins, list):
            raise ValueError("OpenCode plugins must be an array")
        retained = []
        for plugin in plugins:
            package = plugin.get("package") if isinstance(plugin, dict) else plugin
            if package in (entry, legacy_entry):
                options.update(plugin.get("options", {}) if isinstance(plugin, dict) else {})
            else:
                retained.append(plugin)
        config["plugins"] = retained

    options.pop("stateFile", None)
    options.pop("baseUrl", None)
    options["stateDirectory"] = str(project / "data" / "tree-node-opencode")
    user["plugins"].append({"package": entry, "options": options})
    user_store.save(user)
    if project_store.path.is_file():
        project_store.save(local)
    print(f"OpenCode user plugin configured in {user_store.path}")


if __name__ == "__main__":
    main()
