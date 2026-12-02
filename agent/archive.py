"""Bounded ZIP inspection/extraction, shared by upload validation and Pi's skill."""

import argparse
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath

MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_MEMBERS = 2000


def inspect_archive(archive):
    members = archive.infolist()
    if not members or len(members) > MAX_MEMBERS:
        raise ValueError("ZIP must contain between 1 and 2000 entries")
    names, total = set(), 0
    for member in members:
        name = member.filename
        path = PurePosixPath(name)
        mode = stat.S_IFMT(member.external_attr >> 16)
        if (
            not name
            or len(name.encode()) > 500
            or "\\" in name
            or ":" in name
            or path.is_absolute()
            or ".." in name.split("/")
            or mode not in (0, stat.S_IFREG, stat.S_IFDIR)
            or member.flag_bits & 1
            or str(path) in names
        ):
            raise ValueError("ZIP contains unsafe or ambiguous entries")
        names.add(str(path))
        total += member.file_size
        if total > MAX_EXPANDED_BYTES:
            raise ValueError("ZIP expanded data exceeds 256 MiB")
    return members


def unpack(source, destination):
    destination = Path(destination).resolve()
    if not destination.is_relative_to(Path("/workspace")):
        raise ValueError("Extract only inside /workspace")
    if destination.exists():
        raise ValueError("Use a new extraction directory")
    with zipfile.ZipFile(source) as archive:
        members = inspect_archive(archive)
        destination.mkdir(parents=True)
        try:
            total = 0
            for member in members:
                target = destination.joinpath(*PurePosixPath(member.filename).parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as input_file, target.open(
                    "xb"
                ) as output_file:
                    while True:
                        chunk = input_file.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_EXPANDED_BYTES:
                            raise ValueError("ZIP expanded data exceeds 256 MiB")
                        output_file.write(chunk)
            return {"files": len(members), "bytes": total}
        except Exception:
            shutil.rmtree(destination)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("destination")
    arguments = parser.parse_args()
    print(unpack(arguments.source, arguments.destination))
