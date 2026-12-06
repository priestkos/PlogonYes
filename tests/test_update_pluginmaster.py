"""Offline tests for scripts/update_pluginmaster.py (network stubbed)."""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
import urllib.error
import zipfile

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "update_pluginmaster.py"
spec = importlib.util.spec_from_file_location("update_pluginmaster", SCRIPT)
upm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upm)

PUBLISHED = "2026-10-01T12:00:00Z"


COUNT = 7


def url_for(repo, version="1.0.0.0"):
    return f"https://github.com/priestkos/{repo}/releases/download/v{version}/latest.zip"


def manifest(repo, **over):
    m = {"Author": "PriestKos", "Name": repo, "InternalName": repo, "AssemblyVersion": "1.0.0.0",
         "Punchline": "p", "Description": "d", "RepoUrl": f"https://github.com/priestkos/{repo}",
         "Tags": ["t"], "DalamudApiLevel": 15, "Extra": "ignored"}
    m.update(over)
    return m


def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def good_zip(repo, **over):
    return make_zip({f"{repo}.json": json.dumps(manifest(repo, **over)), f"{repo}.deps.json": "{}", f"{repo}.dll": "x"})


def expected_entry(repo, version="1.0.0.0"):
    m = manifest(repo, AssemblyVersion=version)
    e = {k: m[k] for k in upm.MANIFEST_KEYS if k in m}
    e.update(ApplicableVersion="any", IsHide=False, IsTestingExclusive=False, LastUpdate=1790856000,
             DownloadLinkInstall=url_for(repo, version), DownloadLinkUpdate=url_for(repo, version),
             DownloadLinkTesting=url_for(repo, version), DownloadCount=COUNT)
    return e


def http_error(code):
    return urllib.error.HTTPError("u", code, "err", {}, None)


def set_limit(test, name, value):
    """Patch a module limit for one test (also works before the limit exists, so RED is behavioural)."""
    missing = object()
    old = getattr(upm, name, missing)
    setattr(upm, name, value)
    test.addCleanup(lambda: delattr(upm, name) if old is missing else setattr(upm, name, old))


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.releases, self.zips, self.lists = {}, {}, {}
        upm.api_get, upm.download = self.fake_api, self.fake_download

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def fake_api(self, url):
        if "/releases?" in url:  # the all-releases list used for DownloadCount
            pages = self.lists.get(url.split("/")[-2]) or [[self.releases[url.split("/")[-2]]]]
            page = int(url.rsplit("page=", 1)[1])
            return pages[page - 1] if page <= len(pages) else []
        r = self.releases[url.split("/")[-3]]
        if isinstance(r, Exception):
            raise r
        return r

    def fake_download(self, url):
        z = self.zips[url]
        if isinstance(z, Exception):
            raise z
        return z

    def add(self, repo, zbytes=None, release=None):
        self.releases[repo] = release if release is not None else {
            "published_at": PUBLISHED, "assets": [{"name": "latest.zip", "browser_download_url": url_for(repo), "download_count": COUNT}]}
        self.zips[url_for(repo)] = zbytes if zbytes is not None else good_zip(repo)

    def run_main(self, repos, previous=None):
        pathlib.Path("repos.json").write_text(json.dumps(repos), encoding="utf-8")
        if previous is not None:
            pathlib.Path("pluginmaster.json").write_text(json.dumps(previous, indent=2) + "\n", encoding="utf-8")
        err = io.StringIO()
        code = 0
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                upm.main()
            except SystemExit as e:
                code = e.code
        self.last_err = err.getvalue()
        return json.loads(pathlib.Path("pluginmaster.json").read_text(encoding="utf-8")), code, err.getvalue()

    def test_success_format(self):
        self.add("Beta")
        self.add("Alpha")
        self.run_main(["Beta", "Alpha"])
        text = pathlib.Path("pluginmaster.json").read_text(encoding="utf-8")
        want = json.dumps([expected_entry("Alpha"), expected_entry("Beta")], indent=2, ensure_ascii=False) + "\n"
        self.assertEqual(text, want)

    def assert_kept(self, break_repo):
        """Previous entries: Good@0.9 and Bad@0.9. Good updates to 1.0; Bad fails and keeps 0.9."""
        prev = [expected_entry("Bad", "0.9"), expected_entry("Good", "0.9")]
        self.add("Good")
        self.add("Bad")
        break_repo()
        out, code, err = self.run_main(["Good", "Bad"], prev)
        self.assertEqual(out, [expected_entry("Bad", "0.9"), expected_entry("Good")])
        self.assertTrue(code)
        self.assertIn("warning: Bad", err)
        self.assertIn("kept previous entry", err)

    def test_http_errors(self):
        for exc in (http_error(403), http_error(500), http_error(404), urllib.error.URLError("down"), TimeoutError()):
            with self.subTest(exc=exc):
                self.assert_kept(lambda: self.releases.__setitem__("Bad", exc))

    def test_no_latest_zip(self):
        self.assert_kept(lambda: self.releases.__setitem__("Bad", {"published_at": PUBLISHED, "assets": [{"name": "x.zip"}]}))

    def test_download_error(self):
        self.assert_kept(lambda: self.zips.__setitem__(url_for("Bad"), http_error(503)))

    def test_missing_published_at(self):
        self.assert_kept(lambda: self.releases["Bad"].pop("published_at"))

    def test_bad_zips(self):
        cases = {
            "not a zip": b"garbage",
            "zero manifests": make_zip({"Bad.dll": "x"}),
            "two manifests": make_zip({"Bad.json": json.dumps(manifest("Bad")), "Other.json": "{}"}),
            "invalid json": make_zip({"Bad.json": "{nope"}),
            "missing InternalName": make_zip({"Bad.json": json.dumps({k: v for k, v in manifest("Bad").items() if k != "InternalName"})}),
            "missing AssemblyVersion": make_zip({"Bad.json": json.dumps({k: v for k, v in manifest("Bad").items() if k != "AssemblyVersion"})}),
            "missing DalamudApiLevel": make_zip({"Bad.json": json.dumps({k: v for k, v in manifest("Bad").items() if k != "DalamudApiLevel"})}),
        }
        for name, z in cases.items():
            with self.subTest(name):
                self.assert_kept(lambda: self.zips.__setitem__(url_for("Bad"), z))

    def test_previous_matched_by_download_link_not_repourl(self):
        prev = expected_entry("Bad", "0.9")
        prev["RepoUrl"] = "https://elsewhere.example/Bad"
        self.add("Bad")
        self.releases["Bad"] = http_error(500)
        out, code, _ = self.run_main(["Bad"], [prev])
        self.assertEqual(out, [prev])

    def test_failure_without_previous_entry_is_omitted(self):
        self.add("Good")
        self.add("New")
        self.releases["New"] = http_error(404)
        out, code, err = self.run_main(["Good", "New"], [expected_entry("Good")])
        self.assertEqual(out, [expected_entry("Good")])
        self.assertTrue(code)
        self.assertIn("warning: New", err)
        self.assertIn("omitted", err)

    def test_unchanged_output_not_rewritten(self):
        self.add("Good")
        first, _, _ = self.run_main(["Good"])
        path = pathlib.Path("pluginmaster.json")
        os.utime(path, (1, 1))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            upm.main()
        self.assertEqual(out.getvalue(), "pluginmaster.json unchanged\n")
        self.assertEqual(path.stat().st_mtime, 1)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), first)

    def test_nested_json_in_zip_ignored(self):
        self.add("Good", make_zip({"Good.json": json.dumps(manifest("Good")), "sub/x.json": "{}"}))
        out, code, err = self.run_main(["Good"])
        self.assertEqual((out, code), ([expected_entry("Good")], 0), err)

    def test_utf8_bom_manifest(self):
        self.add("Good", make_zip({"Good.json": "\ufeff" + json.dumps(manifest("Good"))}))
        out, code, err = self.run_main(["Good"])
        self.assertEqual((out, code), ([expected_entry("Good")], 0), err)

    def test_download_count_sums_latest_zip_across_pages(self):
        self.add("Good")
        rel = lambda n, name="latest.zip": {"assets": [{"name": name, "download_count": n}]}
        self.lists["Good"] = [[rel(1)] * 99 + [rel(1000, "other.zip")], [rel(5), {"assets": []}]]
        out, code, err = self.run_main(["Good"])
        self.assertEqual((out[0]["DownloadCount"], code), (104, 0), err)

    def test_unchanged_release_not_redownloaded_but_count_refreshed(self):
        self.add("Good")
        self.zips[url_for("Good")] = AssertionError("zip downloaded again")
        prev = dict(expected_entry("Good"), DownloadCount=3, Punchline="from previous run")
        out, code, err = self.run_main(["Good"], [prev])
        self.assertEqual((out, code), ([dict(prev, DownloadCount=COUNT)], 0), err)

    def test_repo_removed_from_repos_json_is_dropped(self):
        self.add("Good")
        out, code, _ = self.run_main(["Good"], [expected_entry("Gone"), expected_entry("Good", "0.9")])
        self.assertEqual((out, code), ([expected_entry("Good")], 0))

    # --- resource bounds -------------------------------------------------

    def limit(self, name, value):
        set_limit(self, name, value)

    def test_zip_member_count_limit_checked_before_zipfile(self):
        self.limit("MAX_ZIP_MEMBERS", 5)
        files = {"Bad.json": json.dumps(manifest("Bad"))}
        files.update({f"f{i}.dll": "x" for i in range(10)})
        real_zipfile = upm.ZipFile

        def no_zipfile(*a, **k):
            zf = real_zipfile(*a, **k)
            if len(zf.infolist()) > 5:
                raise AssertionError("ZipFile built for an archive over the member limit")
            return zf
        upm.ZipFile = no_zipfile
        self.addCleanup(setattr, upm, "ZipFile", real_zipfile)
        self.assert_kept(lambda: self.zips.__setitem__(url_for("Bad"), make_zip(files)))
        self.assertNotIn("AssertionError", self.last_err)

    def test_zip_forged_directory_count_rejected_before_zipfile(self):
        self.limit("MAX_ZIP_MEMBERS", 5)
        files = {"Bad.json": json.dumps(manifest("Bad")), **{f"{i}.dll": "x" for i in range(10)}}
        blob = bytearray(make_zip(files))
        end = blob.rfind(b"PK\x05\x06")
        blob[end + 8:end + 12] = b"\x01\x00\x01\x00"  # lie about the count, not the directory bytes
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(blob)).infolist()), 11)
        original = upm.ZipFile
        def fail_if_opened(*a, **k):
            raise AssertionError("unvalidated central directory reached ZipFile")
        upm.ZipFile = fail_if_opened
        self.addCleanup(setattr, upm, "ZipFile", original)
        with self.assertRaises(ValueError):
            upm.read_manifest(bytes(blob))

    def test_manifest_member_size_limit(self):
        self.limit("MAX_MANIFEST_BYTES", 4096)
        big = json.dumps(manifest("Bad", Description="d" * 10000))
        self.assert_kept(lambda: self.zips.__setitem__(url_for("Bad"), make_zip({"Bad.json": big})))
        self.assertIn("manifest", self.last_err)

    def test_aggregate_uncompressed_size_limit(self):
        self.limit("MAX_TOTAL_UNCOMPRESSED_BYTES", 50_000)
        files = {"Bad.json": json.dumps(manifest("Bad"))}
        files.update({f"f{i}.dll": "\0" * 20_000 for i in range(5)})  # highly compressible
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for n, d in files.items():
                zf.writestr(n, d)
        self.assertLess(len(buf.getvalue()), 50_000)
        self.assert_kept(lambda: self.zips.__setitem__(url_for("Bad"), buf.getvalue()))
        self.assertIn("uncompressed", self.last_err)

    def test_manifest_nesting_depth_limit(self):
        deep = json.dumps(manifest("Bad", Extra="@")).replace('"@"', "[" * 100 + "]" * 100)
        self.assertEqual(json.loads(deep)["Name"], "Bad")  # parseable and complete, only too deep
        self.assert_kept(lambda: self.zips.__setitem__(url_for("Bad"), make_zip({"Bad.json": deep})))
        self.assertIn("depth", self.last_err)

    def test_manifest_brackets_inside_strings_do_not_count(self):
        desc = '[[[[{{{{' * 50 + '\\"[[[' + "\\\\" + '"'
        text = json.dumps(manifest("Good", Description=desc))
        self.add("Good", make_zip({"Good.json": text}))
        out, code, err = self.run_main(["Good"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out[0]["Description"], desc)

    def test_all_rejected_keeps_whole_previous_manifest_bytes(self):
        self.limit("MAX_MANIFEST_BYTES", 64)
        prev = [expected_entry("A", "0.9"), expected_entry("B", "0.9")]
        prev_text = json.dumps(prev, indent=2, ensure_ascii=False) + "\n"
        pathlib.Path("pluginmaster.json").write_text(prev_text, encoding="utf-8")
        self.add("A")
        self.add("B")
        out, code, err = self.run_main(["A", "B"])
        self.assertEqual(pathlib.Path("pluginmaster.json").read_text(encoding="utf-8"), prev_text)
        self.assertTrue(code)
        self.assertEqual(err.count("kept previous entry"), 2, err)


class FakeResp:
    """Stand-in for an urlopen response; records how many body bytes were read."""

    def __init__(self, total, headers=None, chunk=b"x"):
        self.total, self.pos, self.headers, self.chunk = total, 0, headers or {}, chunk
        self.body = None

    @classmethod
    def of(cls, data, headers=None):
        r = cls(len(data), headers)
        r.body = data
        return r

    def read(self, n=-1):
        left = self.total - self.pos
        n = left if n is None or n < 0 else min(n, left)
        if self.body is not None:
            out = self.body[self.pos:self.pos + n]
        else:
            out = self.chunk * n
        self.pos += n
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class NetworkBoundTests(unittest.TestCase):
    def setUp(self):
        self.real_urlopen = upm.urllib.request.urlopen
        self.addCleanup(setattr, upm.urllib.request, "urlopen", self.real_urlopen)

    def serve(self, resp):
        upm.urllib.request.urlopen = lambda *a, **k: resp
        return resp

    def limit(self, name, value):
        set_limit(self, name, value)

    def test_download_streams_and_stops_at_limit(self):
        self.limit("MAX_ARCHIVE_BYTES", 100_000)
        resp = self.serve(FakeResp(10_000_000))
        with self.assertRaises(ValueError):
            upm.download("https://example/latest.zip")
        self.assertLessEqual(resp.pos, 100_000 + 1)

    def test_download_rejects_large_content_length_without_reading(self):
        self.limit("MAX_ARCHIVE_BYTES", 100_000)
        resp = self.serve(FakeResp(10, {"Content-Length": "200000"}))
        with self.assertRaises(ValueError):
            upm.download("https://example/latest.zip")
        self.assertEqual(resp.pos, 0)

    def test_download_valid_returns_exact_bytes(self):
        data = os.urandom(300_000)
        self.serve(FakeResp.of(data, {"Content-Length": str(len(data))}))
        self.assertEqual(upm.download("https://example/latest.zip"), data)

    def test_api_get_streams_and_stops_at_limit(self):
        self.limit("MAX_API_BYTES", 50_000)
        resp = self.serve(FakeResp(5_000_000, chunk=b" "))
        with self.assertRaises(ValueError):
            upm.api_get("https://api.github.com/x")
        self.assertLessEqual(resp.pos, 50_000 + 1)

    def test_api_get_rejects_deep_nesting(self):
        self.serve(FakeResp.of(b"[" * 200 + b"]" * 200))
        with self.assertRaises(ValueError) as cm:
            upm.api_get("https://api.github.com/x")
        self.assertIn("depth", str(cm.exception))

    def test_api_get_rejects_recursion_bomb_before_parse(self):
        self.serve(FakeResp.of(b"[" * 1_000_000))
        with self.assertRaises(ValueError) as cm:
            upm.api_get("https://api.github.com/x")
        self.assertIn("depth", str(cm.exception))

    def test_api_get_valid(self):
        doc = {"published_at": "x", "assets": [{"name": "latest.zip", "body": "[[{{\\\"]]"}]}
        self.serve(FakeResp.of(json.dumps(doc).encode()))
        self.assertEqual(upm.api_get("https://api.github.com/x"), doc)

    def test_json_depth_scanner(self):
        ok = [b'{"a": [1, {"b": "]]]]"}]}', b'"\\"[[[["', b'["\\\\", [[]]]', b"[]", b"1"]
        for t in ok:
            self.assertLessEqual(upm.json_depth(t.decode()), 4, t)
        self.assertEqual(upm.json_depth('[[["]]]"]]]'), 3)
        self.assertEqual(upm.json_depth('{"k\\"": {"v": "\\\\"}}'), 2)


if __name__ == "__main__":
    unittest.main()
