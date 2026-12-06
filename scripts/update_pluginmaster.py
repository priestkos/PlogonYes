#!/usr/bin/env python3
import json
import os
import re
import struct
import sys
import urllib.request
from datetime import datetime
from io import BytesIO
from zipfile import ZipFile

OWNER, REPOS_FILE, OUTPUT = "priestkos", "repos.json", "pluginmaster.json"
MANIFEST_KEYS = (
    "Author", "Name", "InternalName", "AssemblyVersion", "Punchline", "Description",
    "RepoUrl", "Tags", "DalamudApiLevel", "IconUrl", "Changelog", "CategoryTags", "ImageUrls",
)
REQUIRED_KEYS = ("Name", "InternalName", "AssemblyVersion", "DalamudApiLevel")


# Resource bounds. Real values (Dec 2026): largest latest.zip ~4 MB, API pages ~30 KB,
# manifests ~1-2 KB with nesting depth 2, GitHub API JSON depth < 10. Limits keep wide headroom.
MAX_API_BYTES = 32 * 1024 * 1024  # 100 releases x max 125k-char body still fits
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ZIP_MEMBERS = 10_000
MAX_TOTAL_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 64
CHUNK = 64 * 1024

# A JSON string (escapes included) or one structural bracket; strings are skipped whole.
_JSON_TOKEN = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|[\[\]{}]', re.S)


def read_bounded(resp, limit, what):
    """Read resp in chunks, never holding more than limit + 1 bytes; raise if it is larger."""
    length = resp.headers.get("Content-Length")
    if length is not None and length.strip().isdigit() and int(length) > limit:
        raise ValueError(f"{what} too large: Content-Length {int(length)} > {limit}")
    chunks, size = [], 0
    while size <= limit:
        chunk = resp.read(min(CHUNK, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        raise ValueError(f"{what} too large: over {limit} bytes")
    return b"".join(chunks)


def json_depth(text):
    """Maximum [ / { nesting depth of JSON text, ignoring brackets inside strings."""
    depth = deepest = 0
    for m in _JSON_TOKEN.finditer(text):
        c = m.group()
        if c in "[{":
            depth += 1
            if depth > deepest:
                deepest = depth
                if deepest > MAX_JSON_DEPTH:  # stop early on bombs
                    return deepest
        elif c in "]}":
            depth -= 1
    return deepest


def bounded_json(text, what):
    if (depth := json_depth(text)) > MAX_JSON_DEPTH:
        raise ValueError(f"{what} JSON nesting depth {depth} exceeds {MAX_JSON_DEPTH}")
    return json.loads(text)


def api_get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    if token := os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return bounded_json(read_bounded(resp, MAX_API_BYTES, "API response").decode(), "API response")


def download(url):
    with urllib.request.urlopen(url, timeout=120) as resp:
        return read_bounded(resp, MAX_ARCHIVE_BYTES, "archive")


def check_zip_directory(blob):
    """Check the end-of-central-directory record before zipfile builds one object per member."""
    eocd = blob.rfind(b"PK\x05\x06", max(0, len(blob) - 65557))
    if eocd < 0 or len(blob) - eocd < 22:
        raise ValueError("archive has no zip end-of-central-directory record")
    disk_no, cd_disk, disk_entries, total_entries, cd_size, cd_offset, comment_len = struct.unpack_from("<HHHHIIH", blob, eocd + 4)
    if disk_no or cd_disk or disk_entries != total_entries:
        raise ValueError("multi-disk zip archives are not accepted")
    if total_entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        raise ValueError("zip64 archives are not accepted")
    if eocd + 22 + comment_len != len(blob):
        raise ValueError("invalid zip comment length")
    if total_entries > MAX_ZIP_MEMBERS:
        raise ValueError(f"archive has {total_entries} members, over {MAX_ZIP_MEMBERS}")
    # The EOCD count is attacker-controlled; count the central-directory records
    # before ZipFile allocates ZipInfo objects, including when a prefix is present.
    pos, count = eocd - cd_size, 0
    if pos < 0:
        raise ValueError("invalid zip central directory size")
    while pos < eocd:
        if eocd - pos < 46 or blob[pos:pos + 4] != b"PK\x01\x02":
            raise ValueError("invalid zip central directory")
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", blob, pos + 28)
        pos += 46 + name_len + extra_len + comment_len
        count += 1
        if count > MAX_ZIP_MEMBERS:
            raise ValueError(f"archive has more than {MAX_ZIP_MEMBERS} members")
    if pos != eocd or count != total_entries:
        raise ValueError("zip central directory count or size mismatch")


def read_manifest(blob):
    check_zip_directory(blob)
    with ZipFile(BytesIO(blob)) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_MEMBERS:
            raise ValueError(f"archive has {len(infos)} members, over {MAX_ZIP_MEMBERS}")
        if (total := sum(i.file_size for i in infos)) > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise ValueError(f"archive uncompressed size {total} exceeds {MAX_TOTAL_UNCOMPRESSED_BYTES}")
        roots = [i for i in infos if "/" not in i.filename and i.filename.endswith(".json")
                 and not i.filename.endswith(".deps.json")]
        if len(roots) != 1:
            raise ValueError(f"expected one manifest json, found {[i.filename for i in roots]!r}")
        info = roots[0]
        if info.file_size > MAX_MANIFEST_BYTES:
            raise ValueError(f"manifest {info.filename} is {info.file_size} bytes, over {MAX_MANIFEST_BYTES}")
        with zf.open(info) as f:  # declared size can lie; bound the real read too
            data = f.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            raise ValueError(f"manifest {info.filename} expands over {MAX_MANIFEST_BYTES} bytes")
    return bounded_json(data.decode("utf-8-sig"), "manifest")


def download_count(repo):
    """Sum latest.zip downloads over every release of repo (installs and updates, not unique users)."""
    total, page = 0, 1
    while True:
        releases = api_get(f"https://api.github.com/repos/{OWNER}/{repo}/releases?per_page=100&page={page}")
        total += sum(a.get("download_count", 0) for r in releases for a in r.get("assets", []) if a.get("name") == "latest.zip")
        if len(releases) < 100:
            return total
        page += 1


def build_entry(repo, old_entries=()):
    """Return the pluginmaster entry for repo; raise on any problem."""
    release = api_get(f"https://api.github.com/repos/{OWNER}/{repo}/releases/latest")
    asset = next((a for a in release.get("assets", []) if a.get("name") == "latest.zip"), None)
    if not asset:
        raise ValueError("release has no latest.zip asset")
    url = asset["browser_download_url"]
    # Same release as last run: reuse it, since downloading the zip again would inflate its own download count.
    if prev := next((e for e in old_entries if e.get("DownloadLinkInstall") == url), None):
        return {**prev, "DownloadCount": download_count(repo)}
    manifest = read_manifest(download(url))
    if missing := [k for k in REQUIRED_KEYS if k not in manifest]:
        raise ValueError(f"manifest missing {missing}")
    entry = {k: manifest[k] for k in MANIFEST_KEYS if k in manifest}
    entry.update(
        ApplicableVersion="any",
        IsHide=False,
        IsTestingExclusive=False,
        LastUpdate=int(datetime.fromisoformat(release["published_at"].replace("Z", "+00:00")).timestamp()),
        DownloadLinkInstall=url,
        DownloadLinkUpdate=url,
        DownloadLinkTesting=url,
        DownloadCount=download_count(repo),
    )
    return entry


def main():
    with open(REPOS_FILE, encoding="utf-8") as f:
        repos = json.load(f)
    try:
        with open(OUTPUT, encoding="utf-8") as f:
            old_text = f.read()
    except FileNotFoundError:
        old_text = None
    old_entries = json.loads(old_text) if old_text else []
    entries, failed = [], []
    for repo in repos:
        try:
            entries.append(build_entry(repo, old_entries))
        except Exception as err:  # one bad repo must not drop or block the others
            failed.append(repo)
            # RepoUrl can point off GitHub (HuntAlerts); the download link is always ours.
            prefix = f"https://github.com/{OWNER}/{repo}/releases/".lower()
            prev = next((e for e in old_entries if e.get("DownloadLinkInstall", "").lower().startswith(prefix)), None)
            if prev:
                entries.append(prev)
            print(f"warning: {repo}: {type(err).__name__}: {err}; "
                  f"{'kept previous entry' if prev else 'no previous entry, omitted'}", file=sys.stderr)
    entries.sort(key=lambda e: e.get("Name", ""))
    new_text = json.dumps(entries, indent=2, ensure_ascii=False) + "\n"
    if old_text == new_text:
        print(f"{OUTPUT} unchanged")
    else:
        with open(OUTPUT, "w", encoding="utf-8") as f:
            f.write(new_text)
        print(f"wrote {OUTPUT}")
    if failed:
        sys.exit(f"failed repos: {', '.join(failed)}")


if __name__ == "__main__":
    main()
