"""The client-specific profile values come from the client repository's configuration, never from this code."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import registry_fixture  # noqa: F401  Puts the CI modules on the import path.
from plan_policy import rollout_policy
from test_plan_policy import RECORD, plan


OTHER_CLIENT = {"zone": "example.net", "website": {"repository": "site", "pages_project": "other-site"}}
STAGING = {"pages_project": "other-site-dev", "environment": "staging", "host": "dev"}


class ClientConfigTest(unittest.TestCase):
    def use(self, config):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name, "opentofu-client.json")
        if config is not None:
            path.write_text(json.dumps(config))
        patcher = patch.dict(os.environ, {"OPENTOFU_CLIENT_CONFIG": str(path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def zone_policy(self, name):
        return rollout_policy(plan(["create"], None, {**RECORD, "name": name}), "cloudflare-zone")

    def hosting_policy(self, values, resource_type):
        return rollout_policy(plan(["create"], None, values, resource_type), "website-hosting")

    def test_the_zone_profile_owns_the_configured_zones_email_records(self):
        self.use(OTHER_CLIENT)
        self.assertEqual(self.zone_policy("example.net"), "routine")
        self.assertEqual(self.zone_policy("_dmarc.example.net"), "routine")
        self.assertEqual(self.zone_policy("example.com"), "blocked")

    def test_the_hosting_profile_owns_the_configured_pages_project(self):
        self.use(OTHER_CLIENT)
        self.assertEqual(self.hosting_policy({"name": "other-site"}, "cloudflare_pages_project"), "routine")
        self.assertEqual(self.hosting_policy({"name": "example-site"}, "cloudflare_pages_project"), "blocked")

    def test_the_hosting_profile_owns_the_configured_website_environment(self):
        self.use(OTHER_CLIENT)
        environment = {"repository": "site", "environment": "production"}
        self.assertEqual(self.hosting_policy(environment, "github_repository_environment"), "routine")
        self.assertEqual(self.hosting_policy({**environment, "repository": "example-org.github.io"},
                                             "github_repository_environment"), "blocked")

    def test_without_a_client_config_the_client_profiles_own_nothing(self):
        self.use(None)
        self.assertEqual(self.zone_policy("example.com"), "blocked")
        self.assertEqual(self.hosting_policy({"name": "example-site"}, "cloudflare_pages_project"), "blocked")

    def test_a_client_without_a_website_still_owns_its_zone(self):
        self.use({"zone": "example.net"})
        self.assertEqual(self.zone_policy("example.net"), "routine")
        self.assertEqual(self.hosting_policy({"name": "other-site"}, "cloudflare_pages_project"), "blocked")

    def test_a_malformed_client_config_is_an_error(self):
        self.use({"zone": 3})
        with self.assertRaises(ValueError):
            self.zone_policy("example.com")

    def test_the_hosting_profile_owns_a_configured_staging_project_and_environment(self):
        self.use({**OTHER_CLIENT, "website": {**OTHER_CLIENT["website"], "staging": STAGING}})
        self.assertEqual(self.hosting_policy({"name": "other-site-dev"}, "cloudflare_pages_project"), "routine")
        self.assertEqual(self.hosting_policy({"name": "other-site"}, "cloudflare_pages_project"), "routine")
        environment = {"repository": "site", "environment": "staging"}
        self.assertEqual(self.hosting_policy(environment, "github_repository_environment"), "routine")
        self.use(OTHER_CLIENT)
        self.assertEqual(self.hosting_policy({"name": "other-site-dev"}, "cloudflare_pages_project"), "blocked")
        self.assertEqual(self.hosting_policy(environment, "github_repository_environment"), "blocked")

    def test_a_malformed_staging_deployment_is_an_error(self):
        for staging in ("dev", {"pages_project": "x", "environment": "staging"},
                        {**STAGING, "host": "dev.example.net"}, {**STAGING, "environment": "production"},
                        {**STAGING, "pages_project": "other-site"}, {**STAGING, "host": 3}):
            with self.subTest(staging=staging):
                self.use({**OTHER_CLIENT, "website": {**OTHER_CLIENT["website"], "staging": staging}})
                with self.assertRaises(ValueError):
                    self.hosting_policy({"name": "other-site"}, "cloudflare_pages_project")


if __name__ == "__main__":
    unittest.main()
