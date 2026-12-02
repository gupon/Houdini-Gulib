"""Freeze the custom HDAs a hip uses into $HIP/otls.

Each used definition is copied to $HIP/otls (one file per source file),
installed to the hip with a $HIP relative path and marked as preferred.
The preference is saved with the hip, so newer library versions do not
replace the frozen ones when the hip is opened later.
"""
import os
import subprocess
import time

import hou

LOCAL_DIR = "$HIP/otls"
RECORD_FILE = "localized_hdas.txt"
USER_DATA = "localized_hdas"


def _expand(path):
    return os.path.normpath(hou.text.expandString(path))


def _src_key(path):
    return os.path.normcase(_expand(path))


def _is_under(path, root):
    root = _src_key(root).rstrip(os.sep) + os.sep
    return _src_key(path).startswith(root)


def _key(definition):
    return definition.nodeTypeCategory().name() + "/" + definition.nodeTypeName()


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def is_vendor(definition):
    """True for libraries installed by vendors (SideFX Labs, Redshift, ...)."""
    roots = ["$HFS", os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")]
    lib = definition.libraryFilePath()
    return any(_is_under(lib, root) for root in roots if root)


def collect():
    """Return {category/type: HDADefinition} used in the hip.

    Skips Houdini's own HDAs, embedded ones and ones already in $HIP/otls.
    """
    found = {}
    # recurse into locked HDAs to catch nested types
    for node in hou.node("/").allSubChildren(recurse_in_locked_nodes=True,
                                            sync_delayed_definition=True):
        definition = node.type().definition()
        if definition is None:
            continue
        lib = definition.libraryFilePath()
        if lib == "Embedded" or _is_under(lib, "$HFS") or _is_under(lib, LOCAL_DIR):
            continue
        found[_key(definition)] = definition
    return found


def _local_name(lib):
    """Source file name, with the extension this license writes."""
    name = os.path.basename(lib)
    category = hou.licenseCategory()
    if category == hou.licenseCategoryType.Commercial:
        return name
    ext = ".hdalc" if category == hou.licenseCategoryType.Indie else ".hdanc"
    return os.path.splitext(name)[0] + ext


def _dest_names(definitions):
    """Map each source file to a unique file name in $HIP/otls."""
    names = {}
    used = set()
    for definition in sorted(definitions, key=_key):
        lib = definition.libraryFilePath()
        if _src_key(lib) in names:
            continue
        name = _local_name(lib)
        base, ext = os.path.splitext(name)
        index = 2
        # same file name from another folder
        while name.lower() in used:
            name = "%s_%d%s" % (base, index, ext)
            index += 1
        used.add(name.lower())
        names[_src_key(lib)] = name
    return names


def _source_info(lib, git_cache):
    """Git commit of the repo holding lib, or the file date."""
    path = _expand(lib)

    def git(*args):
        out = subprocess.run(["git", "-C", os.path.dirname(path)] + list(args),
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() if out.returncode == 0 else ""

    try:
        top = git("rev-parse", "--show-toplevel")
        if top:
            if top not in git_cache:
                git_cache[top] = git("rev-parse", "HEAD")
            dirty = git("status", "--porcelain", "--", path)
            return "git %s%s" % (git_cache[top], " (modified)" if dirty else "")
    except Exception:
        pass
    return "file date " + time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(os.path.getmtime(path)))


def localize(definitions, save=True):
    """Copy definitions to $HIP/otls, install them to the hip and prefer them.

    Returns {category/type: local file name}.
    """
    if hou.hipFile.isNewFile():
        raise hou.Error("Save the hip first ($HIP is needed).")
    if not definitions:
        return {}

    local_dir = hou.text.expandString(LOCAL_DIR)
    os.makedirs(local_dir, exist_ok=True)
    names = _dest_names(definitions)

    # copy first, before anything is installed (the source objects stay valid)
    files = {}
    records = []
    git_cache = {}
    for definition in sorted(definitions, key=_key):
        lib = definition.libraryFilePath()
        file_name = names[_src_key(lib)]
        definition.copyToHDAFile(local_dir + "/" + file_name)
        files[_key(definition)] = file_name
        records.append("\t".join((_key(definition), file_name, lib,
                                  _source_info(lib, git_cache))))

    # install with a $HIP relative path, then prefer the local copy
    for file_name in sorted(set(files.values())):
        hou.hda.installFile(LOCAL_DIR + "/" + file_name, "Current HIP File")
    for key, file_name in files.items():
        local_path = hou.text.expandString(LOCAL_DIR + "/" + file_name)
        for definition in hou.hda.definitionsInFile(local_path):
            if _key(definition) == key:
                definition.setIsPreferred(True)

    # safety net: record where each type came from
    text = "# localized %s\n%s\n" % (_now(), "\n".join(records))
    with open(local_dir + "/" + RECORD_FILE, "a") as f:
        f.write(text)
    root = hou.node("/")
    root.setUserData(USER_DATA, (root.userData(USER_DATA) or "") + text)

    if save:
        hou.hipFile.save()
    return files


def group_by_folder(found):
    """Return [(folder, vendor, [keys])], own folders first."""
    groups = {}
    for key, definition in found.items():
        folder = os.path.dirname(definition.libraryFilePath().replace("\\", "/"))
        groups.setdefault(folder, (is_vendor(definition), []))[1].append(key)
    return sorted(((folder, vendor, sorted(keys))
                   for folder, (vendor, keys) in groups.items()),
                  key=lambda g: (g[1], g[0].lower()))


def _short_folder(folder):
    """Last two folders, plus the vendor folder name under Program Files."""
    parts = folder.split("/")
    tail = "/".join(parts[-2:])
    for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if root and _is_under(folder, root):
            rel = parts[len(root.replace("\\", "/").rstrip("/").split("/")):]
            return rel[0] + "/.../" + tail if len(rel) > 3 else "/".join(rel)
    return ".../" + tail


def _group_label(folder, keys, max_names=4):
    names = [key.split("/", 1)[1] for key in keys]
    shown = ", ".join(names[:max_names]) + (", ..." if len(names) > max_names else "")
    return "%s    [%d]  %s" % (_short_folder(folder), len(keys), shown)


def run_tool():
    """Shelf entry point: pick library folders in a list, then localize."""
    if hou.hipFile.isNewFile():
        hou.ui.displayMessage("Save the hip first ($HIP is needed).",
                              severity=hou.severityType.Error)
        return
    found = collect()
    if not found:
        hou.ui.displayMessage("No custom HDAs to localize (or already localized).")
        return

    # own folders first and selected, vendor ones last and not selected
    groups = group_by_folder(found)
    labels = [_group_label(folder, keys) for folder, vendor, keys in groups]
    defaults = [i for i, group in enumerate(groups) if not group[1]]
    picked = hou.ui.selectFromList(
        labels, default_choices=defaults, exclusive=False,
        message="Copy all HDAs from the selected library folders to $HIP/otls\n"
                "and prefer them. Vendor folders (Labs, Redshift, ...) are off\n"
                "by default. The hip will be saved.",
        title="Localize HDAs", column_header="Library folder    [count]  HDAs",
        clear_on_cancel=True, width=640, height=360)
    if not picked:
        return

    try:
        files = localize([found[key] for i in picked for key in groups[i][2]])
    except hou.Error as e:
        hou.ui.displayMessage(str(e), severity=hou.severityType.Error)
        return
    hou.ui.displayMessage("Localized %d HDA(s) to $HIP/otls and saved." % len(files),
                          details="\n".join("%s -> %s" % kv for kv in sorted(files.items())))
