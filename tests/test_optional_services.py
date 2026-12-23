import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from home_stack.build import bundle_containers
from home_stack.config import load
from runtime import controller
from runtime.images import OPENWISP_RELEASE_REPOSITORY, image_references


def configured(*apps):
    return load(overrides=("storage.nvme_bulk_mib=4096", "apps=" + json.dumps(apps)))


class ServiceConfigTests(unittest.TestCase):
    def test_transmission_requires_a_configured_pool_and_reserves_peer_ports(self):
        app = {"kind": "transmission", "name": "transmission"}
        with self.assertRaisesRegex(ValueError, "bulk pool"):
            configured(app)
        app["bulk_pool"] = "nvme"
        extra = {"kind": "container", "name": "extra", "image": "docker.io/example/image:latest",
                 "ports": ["51413:4000/udp"], "health": {"kind": "tcp", "port": 51413}}
        with self.assertRaisesRegex(ValueError, "Conflicting host port"):
            configured(app, extra)

    def test_openwisp_defaults_to_published_images_and_workers_share_dashboard(self):
        app, = configured({"kind": "openwisp", "name": "network"})["apps"]
        self.assertTrue(app["auto_update"])
        images = image_references(app)
        self.assertEqual(images["server"], f"{OPENWISP_RELEASE_REPOSITORY}/nginx:latest")
        self.assertEqual(set(images), set(controller.OpenWispApp.components))
        self.assertEqual(images["dashboard"], images["celery"])
        self.assertEqual(images["dashboard"], images["celerybeat"])

    def test_openwisp_ingress_conflicts_with_another_published_port(self):
        with self.assertRaisesRegex(ValueError, "Conflicting host port"):
            configured({"kind": "openwisp", "name": "network", "settings": {"web_port": 9200}},
                       {"kind": "opencloud", "name": "files"})


class OpenWispReleaseTests(unittest.TestCase):
    def setUp(self):
        self.repository = "ghcr.io/example/openwisp-container"
        self.config = configured({"kind": "openwisp", "name": "network", "auto_update": True,
                                  "settings": {"release_repository": self.repository}})
        self.app, = self.config["apps"]

    def test_builder_rejects_mixed_registry_versions(self):
        def skopeo(*args):
            archive = Path(args[-1].split(":")[1])
            if args[1] == "copy":
                archive.write_bytes(b"synthetic archive")
                return ""
            version = "26.09.4" if archive.name == "network-api.tar" else "26.09.5"
            return json.dumps({"os": "linux", "architecture": "arm64",
                               "config": {"Labels": {"org.opencontainers.image.version": version}}})

        with tempfile.TemporaryDirectory() as tmp, patch("home_stack.build.run", side_effect=skopeo):
            with self.assertRaisesRegex(ValueError, "matching release version"):
                bundle_containers(self.config, Path(tmp))

    def test_update_rejects_mixed_versions_before_deploying_and_accepts_a_complete_release(self):
        def inspect_image(*args, **kwargs):
            version = "26.09.4" if mixed and "/api:" in args[-1] else "26.09.5"
            return json.dumps([{"Config": {"Labels": {"org.opencontainers.image.version": version}}}])

        with tempfile.TemporaryDirectory() as tmp:
            app = controller.OpenWispApp(self.config, self.app, Path(tmp))
            app.state["active"] = {"image": {"server": "installed"}}
            with (patch.object(app, "reconcile"), patch.object(app, "pull_images"),
                  patch.object(app, "image", side_effect=lambda ref: ref),
                  patch.object(controller, "command", side_effect=inspect_image),
                  patch.object(app, "deploy") as deploy):
                mixed = True
                with self.assertRaisesRegex(ValueError, "matching release version"):
                    app.update()
                deploy.assert_not_called()
                mixed = False
                app.update()
                deploy.assert_called_once_with(image_references(self.app))


class ServiceStorageTests(unittest.TestCase):
    def test_transmission_places_finished_and_incomplete_files_in_the_same_bulk_generation(self):
        config = configured({"kind": "transmission", "name": "transmission", "bulk_pool": "nvme"})
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            app = controller.TransmissionApp(config, config["apps"][0], root / "state")
            generation = {"data": "gen-" + "1" * 32, "image": "local",
                          "bulk_uuid": "test-pool"}
            app.storage.identities["nvme"] = "test-pool"
            pool = root / "nvme"
            pool.mkdir()
            with patch.object(app.storage, "path", return_value=pool), patch.object(controller.os, "chown"):
                app.prepare_bulk_root()
                app.data(generation).mkdir()
                app.bulk_data(generation).mkdir(parents=True)
                app.seed(app.data(generation))
                downloads = app.bulk_data(generation)
                self.assertIn((downloads, "/downloads", "z"), app.mount_specs(generation))
                settings = json.loads((app.data(generation) / "settings.json").read_text())
                self.assertEqual(settings["download-dir"], "/downloads/complete")
                self.assertEqual(settings["incomplete-dir"], "/downloads/incomplete")
                self.assertTrue(settings["incomplete-dir-enabled"])
                self.assertTrue(settings["rpc-authentication-required"])
                self.assertTrue((downloads / "complete").is_dir())
                self.assertTrue((downloads / "incomplete").is_dir())
                with patch.object(controller, "command") as run:
                    app.start(generation)
                self.assertEqual(run.call_args.args[-2:], ("--config-dir", "/config"))
                self.assertNotIn("--download-dir", run.call_args.args)


if __name__ == "__main__":
    unittest.main()
