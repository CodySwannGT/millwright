"""How a release hands a change to an installed controller: inline, in one request, or as a file that it names.

One request holds 16 MiB at most (LIMIT in src/main.rs). A controller says, typed, that it takes a change from a file, and
how large: help's features.edit_file (#495). Without that a change too large for one request stops here, with the reason,
and is never sent to fail at the controller. Used by .github/previous.py and scripts/dogfood.py, the release recipe.
"""
import hashlib
import json
import os
from pathlib import Path

REQUEST = 16 << 20


class TooLarge(SystemExit):
    pass


def edit(patch, described, folder, request):
    """The edit to submit for `patch`. `described` is the controller's help; `folder` a private folder for the file;
    `request(edit)` the whole request as it would be sent with that edit."""
    feature = (described.get("features") or {}).get("edit_file")
    data = patch.encode()
    if feature is not None:
        limit = feature.get("max_bytes") if isinstance(feature, dict) else None
        if type(limit) is not int:
            raise TooLarge(f"The controller's features.edit_file is not understood: {feature!r}. Nothing was submitted.")
        if len(data) > limit:
            raise TooLarge(f"The change is {len(data)} bytes. The controller takes a file of {limit} bytes at most. "
                           "Nothing was submitted.")
        path = Path(folder) / "change.patch"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())
    size = len(json.dumps(request(patch)).encode())
    if size > REQUEST:
        raise TooLarge(f"The change needs a request of {size} bytes, over the {REQUEST} that one request holds, and this "
                       "controller does not say that it takes a change from a file (help's features.edit_file). Nothing "
                       "was submitted.")
    return patch
