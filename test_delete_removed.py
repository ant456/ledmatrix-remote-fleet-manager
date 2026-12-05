"""POST /removed/<id>/delete: permanently delete a removed device's archived folders.

Run: python -m unittest test_delete_removed -v      (shares its setup with test_auth.py)

Uses a throwaway instances/ tree and removed_devices.json, so nothing real is touched.
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from test_auth import fleet, instances, logged_in_client  # noqa: F401  (importing it also sets the test env)

ID = "9b3f3dcc669448c2"
OTHER = "9b3f3dcc669448c2-extra"   # a different, valid id that merely starts with ID plus a dash


class DeleteBase(unittest.TestCase):
    def setUp(self):
        fleet.app.config["TESTING"] = True
        fleet._failures.clear()
        self.root = fleet.Path(tempfile.mkdtemp(prefix="fleet-del-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dir = self.root / "instances"
        (self.dir / "_removed").mkdir(parents=True)
        self.devices_path = self.root / "devices.json"
        self.devices_path.write_text('{"public_url_template": "https://x.example/{short_id}", "devices": []}')
        for patch in (mock.patch.object(instances, "INSTANCES_DIR", self.dir),
                      mock.patch.object(fleet, "REMOVED_PATH", self.root / "removed_devices.json"),
                      mock.patch.object(fleet, "DEVICES_PATH", self.devices_path)):
            patch.start()
            self.addCleanup(patch.stop)
        self.client = logged_in_client()

    def archive(self, name, files=("config.json", "plugin-repos/clock/manifest.json")):
        folder = self.dir / "_removed" / name
        for rel in files:
            target = folder / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("saved")
        return folder

    def remember(self, *ids):
        fleet.save_removed({i: {"name": f"Device {i[:8]}", "removed_at": "2026-01-01 10:00:00"} for i in ids})

    def delete(self, device_id=ID, client=None):
        return (client or self.client).post(f"/removed/{device_id}/delete")

    @staticmethod
    def notice(response):
        return parse_qs(urlsplit(response.headers["Location"]).query).get("notice", [""])[0]


class DeleteBehaviour(DeleteBase):
    def test_a_visitor_cannot_delete(self):
        folder = self.archive(f"{ID}-20260101-100000")
        self.remember(ID)
        response = self.delete(client=fleet.app.test_client())
        self.assertTrue(response.headers["Location"].startswith("/login"))
        self.assertTrue(folder.exists())
        self.assertIn(ID, fleet.load_removed())

    def test_deletes_every_archive_of_the_device_and_forgets_it(self):
        folders = [self.archive(f"{ID}-20260101-100000"), self.archive(f"{ID}-20260202-120000"),
                   self.archive(f"{ID}-20260202-120000-2")]
        self.remember(ID)
        response = self.delete()
        self.assertEqual((response.status_code, response.headers["Location"].split("?")[0]), (302, "/"))
        self.assertFalse(any(f.exists() for f in folders))
        self.assertNotIn(ID, fleet.load_removed())
        self.assertIn("Permanently deleted Device 9b3f3dcc (3 saved folders)", self.notice(response))

    def test_it_leaves_other_devices_and_their_archives_alone(self):
        mine = self.archive(f"{ID}-20260101-100000")
        similar = self.archive(f"{OTHER}-20260101-100000")           # a naive "<id>-*" glob would delete this
        other = self.archive("aaaa1111bbbb2222-20260101-100000")
        stray = self.dir / "_removed" / f"{ID}-notes"                 # not an archive name: not ours to delete
        stray.mkdir()
        self.remember(ID, OTHER, "aaaa1111bbbb2222")
        self.delete()
        self.assertFalse(mine.exists())
        self.assertTrue(similar.exists() and other.exists() and stray.exists())
        self.assertEqual(sorted(fleet.load_removed()), sorted([OTHER, "aaaa1111bbbb2222"]))

    def test_restore_is_impossible_afterwards(self):
        self.archive(f"{ID}-20260101-100000")
        self.remember(ID)
        self.delete()
        with mock.patch.object(fleet, "reconcile") as reconcile:
            self.assertEqual(self.client.post(f"/removed/{ID}/restore").status_code, 404)
        reconcile.assert_not_called()
        self.assertEqual(self.delete().status_code, 404)             # and a second delete finds nothing



class DeleteSafety(DeleteBase):
    def test_nothing_outside_removed_is_deleted_and_symlinks_are_not_followed(self):
        live = self.dir / ID                                          # a live instance with the same id
        (live / "data").mkdir(parents=True)
        (live / "config.json").write_text("live")
        precious = self.root / "precious"
        precious.mkdir()
        (precious / "keep.txt").write_text("keep")
        link = self.dir / "_removed" / f"{ID}-20260101-100000"
        try:
            link.symlink_to(precious, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges on this machine")
        self.remember(ID)
        response = self.delete()
        self.assertTrue((precious / "keep.txt").exists())
        self.assertTrue((live / "config.json").exists())
        self.assertIn("still exists", self.notice(response))          # says so, rather than staying silent

    def test_a_read_only_file_does_not_block_the_delete(self):
        pack = "plugin-repos/p/.git/objects/pack/x.pack"
        folder = self.archive(f"{ID}-20260101-100000", files=(pack,))
        os.chmod(folder / pack, 0o444)                                # how git leaves its packs on Windows
        self.remember(ID)
        self.delete()
        self.assertFalse(folder.exists())
        self.assertNotIn(ID, fleet.load_removed())

    def test_a_folder_that_will_not_delete_keeps_the_device_listed_so_it_can_be_retried(self):
        gone, stuck = self.archive(f"{ID}-20260101-100000"), self.archive(f"{ID}-20260202-120000")
        self.remember(ID)
        real = instances._rmtree

        def flaky(path):
            if path.name.endswith("20260202-120000"):
                raise PermissionError("in use by another process")
            real(path)
        with mock.patch.object(instances, "_rmtree", side_effect=flaky):
            response = self.delete()
        self.assertIn("Could not delete everything", self.notice(response))
        self.assertFalse(gone.exists())
        self.assertTrue(stuck.exists())
        self.assertIn(ID, fleet.load_removed())                       # still listed: the way back to try again
        self.assertEqual(self.delete().status_code, 302)              # the retry works
        self.assertFalse(stuck.exists())
        self.assertNotIn(ID, fleet.load_removed())

    def test_the_relay_and_the_device_are_never_contacted(self):
        self.archive(f"{ID}-20260101-100000")
        self.remember(ID)
        with mock.patch.object(fleet.requests, "get") as get, mock.patch.object(fleet.requests, "post") as post, \
                mock.patch.object(fleet, "_ctl_send") as send, mock.patch.object(fleet, "discover_devices") as disc:
            self.delete()
        for fake in (get, post, send, disc):
            fake.assert_not_called()

    def test_devices_json_and_its_template_are_untouched(self):
        before = self.devices_path.read_text()
        self.archive(f"{ID}-20260101-100000")
        self.remember(ID)
        self.delete()
        self.assertEqual(self.devices_path.read_text(), before)


class DeleteButton(DeleteBase):
    def page(self):
        with mock.patch.object(fleet, "reconcile", return_value=0), \
                mock.patch.object(fleet, "load_devices", return_value=[]), \
                mock.patch.object(fleet, "_public_url_template", return_value=""):
            return self.client.get("/").get_data(as_text=True)

    def test_the_removed_list_shows_both_buttons_and_the_strong_confirm(self):
        self.remember(ID)
        html = self.page()
        self.assertIn(f'action="/removed/{ID}/restore"', html)
        self.assertIn(f'action="/removed/{ID}/delete"', html)
        self.assertIn("Permanently delete all of Device 9b3f3dcc", html)
        self.assertIn("This cannot be undone", html)
        self.assertRegex(html, r'value="Delete permanently" style="background:#e06060;color:#fff"')
        self.assertLess(html.index('value="Restore"'), html.index('value="Delete permanently"'))

    def test_the_delete_button_is_not_shown_when_nothing_is_removed(self):
        html = self.page()
        self.assertNotIn("Delete permanently", html.replace(".removed", ""))
        self.assertNotIn('value="Delete permanently"', html)

    def test_a_name_with_quotes_cannot_break_out_of_the_confirm(self):
        fleet.save_removed({ID: {"name": "Bob's \"TV\"</script><b>", "removed_at": "2026-01-01 10:00:00"}})
        html = self.page().split("Removed devices", 1)[1]
        self.assertNotIn("</script><b>", html)
        self.assertNotIn("<b>", html)


if __name__ == "__main__":
    unittest.main()

    def test_it_only_works_for_a_device_in_the_removed_list(self):
        folder = self.archive(f"{ID}-20260101-100000")
        self.remember("aaaa1111bbbb2222")
        self.assertEqual(self.delete().status_code, 404)
        self.assertTrue(folder.exists())

    def test_a_bad_device_id_is_not_found_and_touches_nothing(self):
        folder = self.archive(f"{ID}-20260101-100000")
        self.remember(ID)
        for bad in ("..", "a.b", "a%2f..%2f", "x" * 65):
            self.assertEqual(self.delete(bad).status_code, 404, bad)
        self.assertTrue(folder.exists())

    def test_a_device_with_nothing_archived_can_still_be_dropped_from_the_list(self):
        self.remember(ID)                                             # e.g. the archive was already deleted by hand
        response = self.delete()
        self.assertIn("no saved folders", self.notice(response))
        self.assertNotIn(ID, fleet.load_removed())
