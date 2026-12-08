#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
python3 - <<'PY'
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

target = Path("dist/crowdraw-skill.zip")
target.parent.mkdir(exist_ok=True)
with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
    for name in ("SKILL.md", "COMPOSITION.md", "SCENE.md", "crowdraw.py"):
        archive.write(Path("skill/crowdraw") / name, "crowdraw/" + name)
    archive.write("LICENSE", "crowdraw/LICENSE")
print(target)
PY
