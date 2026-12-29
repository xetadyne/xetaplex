# SPDX-License-Identifier: GPL-2.0-only
"""Check the layer binding without downloading a source or running an image."""

import json
from pathlib import Path
import tempfile
import unittest

import busybox_sources


class BusyBoxTests(unittest.TestCase):
    """Exercise the actual layer pins, including a changed image at the same tag."""

    def test_layer(self):
        """A replacement layer requires an explicit source review."""
        images = json.loads(busybox_sources.LOCK.read_bytes())["images"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cpu, pin in images.items():
                digest = "sha256:" + pin["layerSha256"]
                data = {"cpu": cpu, "layers": {digest: {}}, "images": [{
                    "name": "example.invalid/test/mirrored-library-busybox:1.38.0",
                    "layers": [digest],
                }]}
                (root / f"k3s-{cpu}.json").write_text(json.dumps(data))
            result = busybox_sources.revisions(root, images)
            self.assertEqual(result, {k: v["revision"] for k, v in images.items()})
            images["amd64"]["layerSha256"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "review the BusyBox layer"):
                busybox_sources.revisions(root, images)


if __name__ == "__main__":
    unittest.main()
