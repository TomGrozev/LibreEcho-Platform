"""ui/apply_target_web.sh: a product target's web pages and API paths reach the
image's web root.

The Lidar dev build 0.15.0-1a3d5f2 served the empty web/js/target.js stub and
an openapi.json without /radio: the bundle copied web/ but not the UI's
src/adapter/targets/lidar overlay.  These run the real helper on a synthetic
UI source, so no device, toolchain or UI checkout is needed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
HELPER = TOOLS / "ui/apply_target_web.sh"
BUNDLE = TOOLS / "ui/build_ui_bundle.sh"

# The UI's merge tool when a checkout is available (CI: .test-ui), else a
# stand-in with the same contract: add paths, refuse to redefine one.
UI_SOURCE = Path(os.environ.get("LIBREECHO_OTA_UI_SOURCE", TOOLS.parents[1] / ".test-ui"))
REAL_MERGE = UI_SOURCE / "tools/merge-openapi-paths.py"
STAND_IN_MERGE = textwrap.dedent("""\
    import json, sys
    document = json.load(open(sys.argv[1]))
    for path, item in json.load(open(sys.argv[2]))["paths"].items():
        if path in document.setdefault("paths", {}):
            raise SystemExit(path + " is already in the shared document")
        document["paths"][path] = item
    json.dump(document, open(sys.argv[1], "w"))
""")

STUB = "// Targets with their own pages replace this file.\n"
PAGES = "window.LIBREECHO_TARGET_PAGES = { 'Smart Home Hub': () => {} };\n"


class ApplyTargetWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ui = self.tmp / "ui"
        (self.ui / "web/js").mkdir(parents=True)
        (self.ui / "tools").mkdir()
        (self.ui / "web/js/target.js").write_text(STUB)
        (self.ui / "web/js/app.js").write_text("app();\n")
        (self.ui / "web/openapi.json").write_text(json.dumps({"openapi": "3.1.0", "paths": {"/status": {}}}))
        if REAL_MERGE.is_file():
            shutil.copy(REAL_MERGE, self.ui / "tools/merge-openapi-paths.py")
        else:
            (self.ui / "tools/merge-openapi-paths.py").write_text(STAND_IN_MERGE)
        self.web = self.tmp / "bundle/share/libreecho/web"
        shutil.copytree(self.ui / "web", self.web)   # what build_ui_bundle.sh does first

    def lidar(self, pages=PAGES, paths=("/radio", "/radio/zigbee-map")):
        target = self.ui / "src/adapter/targets/lidar"
        (target / "web/js").mkdir(parents=True)
        (target / "web/js/target.js").write_text(pages)
        (target / "web/js/supported-devices.js").write_text("devices('lidar');\n")
        (target / "openapi-paths.json").write_text(json.dumps({"paths": {p: {"get": {}} for p in paths}}))

    def run_helper(self, target="lidar"):
        return subprocess.run(["bash", str(HELPER), str(self.ui), target, str(self.web)],
                              capture_output=True, text=True)

    def test_lidar_pages_replace_the_stub_and_api_paths_are_served(self):
        self.lidar()
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.web / "js/target.js").read_text(), PAGES)
        self.assertEqual((self.web / "js/supported-devices.js").read_text(), "devices('lidar');\n")
        self.assertEqual((self.web / "js/app.js").read_text(), "app();\n")
        served = json.loads((self.web / "openapi.json").read_text())["paths"]
        self.assertEqual(set(served), {"/status", "/radio", "/radio/zigbee-map"})
        self.assertIn("target API paths merged: 2", result.stdout)

    def test_a_target_without_an_overlay_is_untouched(self):
        before = {p: p.read_bytes() for p in self.web.rglob("*") if p.is_file()}
        result = self.run_helper("radar_puffin")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p: p.read_bytes() for p in self.web.rglob("*") if p.is_file()}, before)

    def test_a_path_the_shared_document_already_has_fails_the_build(self):
        self.lidar(paths=("/status",))
        self.assertNotEqual(self.run_helper().returncode, 0)

    def test_paths_without_the_merge_tool_fail_the_build(self):
        self.lidar()
        (self.ui / "tools/merge-openapi-paths.py").unlink()
        result = self.run_helper()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("merge-openapi-paths.py", result.stderr)

    def test_a_symlinked_overlay_is_refused(self):
        elsewhere = self.tmp / "elsewhere/js"
        elsewhere.mkdir(parents=True)
        (elsewhere / "target.js").write_text("evil();\n")
        (self.ui / "src/adapter/targets/lidar").mkdir(parents=True)
        (self.ui / "src/adapter/targets/lidar/web").symlink_to(elsewhere.parent)
        result = self.run_helper()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.web / "js/target.js").read_text(), STUB)

    def test_bundle_applies_the_overlay_for_lidar_only_after_copying_web(self):
        source = BUNDLE.read_text()
        copy = source.index('cp -R "$UI_SOURCE/web/." "$OUTPUT/share/libreecho/web/"')
        call = source.index('bash "$SCRIPT_DIR/apply_target_web.sh" "$UI_SOURCE" "$UI_TARGET" "$OUTPUT/share/libreecho/web"')
        guard = source.rindex('if [[ "$UI_TARGET" == lidar ]]; then', 0, call)
        self.assertLess(copy, guard)
        self.assertNotIn("\nfi\n", source[guard:call], "the call must sit inside the Lidar guard")
        # ...and before the manifest hashes the staged files.
        self.assertLess(call, source.index("> \"$OUTPUT/share/libreecho/ui-manifest.txt\""))
        self.assertIn("src/adapter/targets/lidar/web/js/target.js", source[guard:call])
        self.assertTrue(os.access(HELPER, os.X_OK))


if __name__ == "__main__":
    unittest.main()
