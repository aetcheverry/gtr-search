"""
Add the GtR Search connector (gtr_mcp.py) to Claude Desktop on Windows.

Run it from the environment that has the MCP package installed, with Claude Desktop
fully closed (quit it from the system tray first):

    python add_to_claude_desktop.py                      add or update the "gtr-search" entry
    python add_to_claude_desktop.py --export-dir FOLDER  ... and set the default folder for
                                                         CSV exports (otherwise Claude asks)
    python add_to_claude_desktop.py --no-export-dir      remove the default export folder
    python add_to_claude_desktop.py --remove             take the entry out again
    python add_to_claude_desktop.py --show               show the config file and its servers

It finds Claude Desktop's config file (the packaged app keeps it in
%LOCALAPPDATA%\\Claude-Data\\claude_<id>\\, older installs in %APPDATA%\\Claude\\),
saves a backup next to it (.bak) and writes an entry that starts this environment's
Python directly, so the connector starts quickly. Other servers (e.g. mendeley) are kept.
Standard library only.
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys

NAME = "gtr-search"
EXPORT_ENV = "GTR_EXPORT_DIR"
CONFIG_NAME = "claude_desktop_config.json"


def candidate_configs():
    """Existing Claude Desktop config files, newest first."""
    local = os.environ.get("LOCALAPPDATA", "")
    roaming = os.environ.get("APPDATA", "")
    paths = []
    if local:
        paths += glob.glob(os.path.join(local, "Claude-Data", "claude_*", CONFIG_NAME))
    if roaming:
        paths.append(os.path.join(roaming, "Claude", CONFIG_NAME))
    found = [p for p in paths if os.path.isfile(p)]
    return sorted(found, key=os.path.getmtime, reverse=True), paths


def claude_running():
    if sys.platform != "win32":
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Claude.exe", "/NH"],
                             capture_output=True, text=True, timeout=15).stdout
        return "claude.exe" in out.lower()
    except Exception:
        return False


def load(path):
    with open(path, encoding="utf-8-sig") as f:
        text = f.read().strip()
    return json.loads(text) if text else {}


def save(path, data):
    shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description="Add the GtR Search connector to Claude Desktop.")
    ap.add_argument("--remove", action="store_true", help="remove the gtr-search entry")
    ap.add_argument("--show", action="store_true", help="show the config file and its servers, change nothing")
    ap.add_argument("--config", help="path of claude_desktop_config.json, if it isn't found automatically")
    ap.add_argument("--export-dir", metavar="FOLDER", help="default folder for CSV exports (created if needed)")
    ap.add_argument("--no-export-dir", action="store_true", help="remove the default export folder")
    args = ap.parse_args()

    if args.config:
        configs, checked = ([args.config] if os.path.isfile(args.config) else []), [args.config]
    else:
        configs, checked = candidate_configs()
    if not configs:
        sys.exit("No Claude Desktop config file found. Looked in:\n  " + "\n  ".join(checked or ["(nowhere)"])
                 + "\nOpen Claude Desktop once, quit it, and run this again, or pass --config PATH.")
    path = configs[0]
    if len(configs) > 1:
        print("Several config files found; using the most recently changed:")
        for p in configs:
            print(("  * " if p == path else "    ") + p)

    try:
        data = load(path)
    except ValueError as e:
        sys.exit(f"{path} is not valid JSON ({e}). Fix or restore it first; nothing was changed.")
    servers = data.setdefault("mcpServers", {})

    if args.show:
        print(f"Config: {path}")
        print(json.dumps(servers, indent=2) if servers else "No MCP servers configured.")
        return

    if claude_running():
        sys.exit("Claude Desktop is still running. Quit it from the system tray (right-click the icon, "
                 "Quit), then run this again. Nothing was changed.")

    if args.remove:
        if NAME not in servers:
            print(f"No '{NAME}' entry in {path}; nothing to do.")
            return
        del servers[NAME]
        save(path, data)
        print(f"Removed '{NAME}' from {path} (backup: {path}.bak).")
        return

    here = os.path.dirname(os.path.abspath(__file__))
    server = os.path.join(here, "gtr_mcp.py")
    if not os.path.isfile(server):
        sys.exit(f"gtr_mcp.py not found next to this script ({here}).")
    try:
        import mcp  # noqa: F401
    except ImportError:
        sys.exit("The MCP package is not installed in this environment. Run "
                 "'pip install -r requirements-mcp.txt' first, then this script again.")

    old = servers.get(NAME)
    entry = {"command": sys.executable, "args": [server]}
    env = dict((old or {}).get("env") or {})          # keep settings from an earlier run
    if args.no_export_dir:
        env.pop(EXPORT_ENV, None)
    elif args.export_dir:
        folder = os.path.abspath(os.path.expandvars(os.path.expanduser(args.export_dir.strip('"'))))
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            sys.exit(f"Can't create the export folder {folder} ({e}). Nothing was changed.")
        env[EXPORT_ENV] = folder
    if env:
        entry["env"] = env
    if old == entry:
        print(f"'{NAME}' is already set up in {path}; nothing changed.")
        return
    servers[NAME] = entry
    save(path, data)
    print(f"{'Updated' if old else 'Added'} '{NAME}' in {path}")
    print(f"  command: {entry['command']}")
    print(f"  args:    {entry['args'][0]}")
    print(f"  CSV exports: {env.get(EXPORT_ENV) or 'no default folder; Claude will ask where to save'}")
    print(f"Backup of the previous file: {path}.bak")
    others = [n for n in servers if n != NAME]
    if others:
        print("Other servers kept: " + ", ".join(others))
    print("\nStart Claude Desktop again and open a NEW chat that runs on this computer; "
          "the GtR tools appear in its tools menu.")


if __name__ == "__main__":
    main()
