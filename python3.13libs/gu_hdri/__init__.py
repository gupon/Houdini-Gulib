"""GU HDRI Browser.

Layers:
    core       -- library layout, read-only scan, user config (no DCC / Qt / numpy)
    build      -- make missing low / thumb / metadata (OpenImageIO + numpy + Pillow)
    widget     -- generic PySide6 browser widget (no DCC)
    houdini    -- Houdini adapter + Python Panel entry

Library layout:  <root>/<Library>/full|low|thumb/<name>.<ext> + hdri_library.json
Update a library:  hython -m gu_hdri.build <root>
"""

__version__ = "0.2.0"
