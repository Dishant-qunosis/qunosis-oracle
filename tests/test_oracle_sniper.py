"""Offline tests: every OCI call is mocked, nothing is created.

Run:  python -m unittest discover -s tests -v
"""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import oci  # noqa: E402
from oci._vendor import requests  # noqa: E402  (the SDK's vendored copy)

import oracle_sniper as s  # noqa: E402

FAKE_KEY = "-----BEGIN PRIVATE KEY-----\nMIIfake\n-----END PRIVATE KEY-----"
AD1 = "Abcd:AP-MUMBAI-1-AD-1"
AD2 = "Abcd:AP-MUMBAI-1-AD-2"

BASE_ENV = {
    "OCI_TENANCY_OCID": "ocid1.tenancy.oc1..aaaa",
    "OCI_USER_OCID": "ocid1.user.oc1..bbbb",
    "OCI_FINGERPRINT": ":".join(["ab"] * 16),
    "OCI_PRIVATE_KEY": FAKE_KEY,
    "SSH_PUBLIC_KEY": "ssh-ed25519 AAAAC3Nz test",
    "OCI_REGION": "ap-mumbai-1",
}


def svc_err(status, code, message=""):
    return oci.exceptions.ServiceError(status, code, {}, message)


CAP = lambda: svc_err(500, "InternalError", "Out of host capacity.")  # noqa: E731
LIMIT = lambda: svc_err(400, "LimitExceeded", "The following service limits were exceeded: standard-a1-core-count")  # noqa: E731


def cfg(**env):
    return s.load_config({**BASE_ENV, **env})


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, secs):
        self.sleeps.append(secs)
        self.t += secs


def make_clients(launch_effects, instances_seq=None, states=("RUNNING",), home="ap-mumbai-1",
                 ads=(AD1,)):
    """Build mocked OCI clients. launch_effects: list of exceptions or 'ok'."""
    identity = mock.Mock()
    identity.list_region_subscriptions.return_value = NS(data=[
        NS(region_name=home, is_home_region=True)])
    identity.list_availability_domains.return_value = NS(data=[NS(name=a) for a in ads])

    compute = mock.Mock()
    instances_seq = list(instances_seq or [[]])
    compute.list_instances.side_effect = lambda **kw: NS(
        data=instances_seq.pop(0) if len(instances_seq) > 1 else instances_seq[0],
        has_next_page=False, next_page=None)
    compute.list_images.return_value = NS(data=[NS(display_name="Canonical-Ubuntu-24.04-aarch64", id="ocid1.image.x")])

    def launch(details, **kw):
        eff = launch_effects.pop(0)
        if isinstance(eff, Exception):
            raise eff
        return NS(data=NS(id="ocid1.instance.new"))
    compute.launch_instance.side_effect = launch
    states = list(states)
    compute.get_instance.side_effect = lambda _id: NS(data=NS(
        lifecycle_state=states.pop(0) if len(states) > 1 else states[0]))
    compute.list_vnic_attachments.return_value = NS(data=[])

    network = mock.Mock()
    network.list_subnets.return_value = NS(data=[NS(id="ocid1.subnet.x", prohibit_public_ip_on_vnic=False,
                                                    route_table_id="rt")], has_next_page=False, next_page=None)
    network.get_route_table.return_value = NS(data=NS(route_rules=[
        NS(network_entity_id="ocid1.internetgateway.x", destination="0.0.0.0/0")]))
    limits = mock.Mock()
    limits.get_resource_availability.return_value = NS(data=NS(used=0, available=2))
    return s.Clients(identity=identity, compute=compute, network=network, limits=limits)


class Base(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        p1 = mock.patch.object(s, "_now", self.clock.now)
        p2 = mock.patch.object(s, "_sleep", self.clock.sleep)
        p3 = mock.patch.object(s, "send_email")
        self.out = io.StringIO()
        p4 = redirect_stdout(self.out)
        for p in (p1, p2):
            p.start()
            self.addCleanup(p.stop)
        self.email = p3.start()
        self.addCleanup(p3.stop)
        p4.__enter__()
        self.addCleanup(p4.__exit__, None, None, None)
        # list_call_get_all_results: just call through once
        p5 = mock.patch.object(s.oci.pagination, "list_call_get_all_results",
                               lambda fn, **kw: fn(**kw))
        p5.start()
        self.addCleanup(p5.stop)


# --------------------------------------------------------------------------- #


class TestConfig(unittest.TestCase):
    def test_valid_minimal(self):
        c = cfg()
        self.assertEqual(c.compartment, BASE_ENV["OCI_TENANCY_OCID"])
        self.assertEqual(c.sizes, [(2.0, 12.0), (1.0, 6.0)])
        self.assertEqual(c.run_minutes, 12)
        self.assertFalse(c.dry_run)

    def test_reports_all_missing(self):
        with self.assertRaises(s.ConfigError) as ctx:
            s.load_config({})
        msg = str(ctx.exception)
        for name in ("OCI_TENANCY_OCID", "OCI_USER_OCID", "OCI_FINGERPRINT", "OCI_PRIVATE_KEY", "SSH_PUBLIC_KEY"):
            self.assertIn(name, msg)

    def test_bad_values(self):
        for env, needle in [
            ({"OCI_FINGERPRINT": "nope"}, "OCI_FINGERPRINT"),
            ({"OCI_USER_OCID": "ocid1.tenancy.x"}, "OCI_USER_OCID"),
            ({"SSH_PUBLIC_KEY": FAKE_KEY}, "SSH_PUBLIC_KEY"),
            ({"OCI_PRIVATE_KEY": "just text"}, "OCI_PRIVATE_KEY"),
            ({"SHAPE_CONFIGS": "2-12"}, "SHAPE_CONFIGS"),
            ({"BOOT_VOLUME_GB": "500"}, "BOOT_VOLUME_GB"),
            ({"RETRY_INTERVAL_SECONDS": "5"}, "RETRY_INTERVAL_SECONDS"),
            ({"OCI_REGION": "Mumbai"}, "OCI_REGION"),
        ]:
            with self.subTest(env=env), self.assertRaises(s.ConfigError) as ctx:
                cfg(**env)
            self.assertIn(needle, str(ctx.exception))

    def test_escaped_newlines_in_key_are_fixed(self):
        c = cfg(OCI_PRIVATE_KEY=FAKE_KEY.replace("\n", "\\n"))
        self.assertIn("\nMIIfake\n", c.private_key)

    def test_fixed_shape_single_size(self):
        self.assertEqual(cfg(SHAPE="VM.Standard.E2.1.Micro").sizes, [(0, 0)])

    def test_ad_list(self):
        self.assertEqual(cfg(OCI_AVAILABILITY_DOMAIN="AD-1, AD-3").availability_domains, ["AD-1", "AD-3"])
        self.assertEqual(cfg(OCI_AVAILABILITY_DOMAIN="all").availability_domains, [])


class TestClassify(unittest.TestCase):
    def test_categories(self):
        cases = [
            (CAP(), s.CAPACITY),
            (svc_err(500, "InternalError", "Out of capacity for shape VM.Standard.A1.Flex"), s.CAPACITY),
            (svc_err(429, "TooManyRequests", "Too many requests"), s.RATE_LIMIT),
            (LIMIT(), s.LIMIT),
            (svc_err(400, "QuotaExceeded", "quota"), s.LIMIT),
            (svc_err(401, "NotAuthenticated", "bad sig"), s.AUTH),
            (svc_err(404, "NotAuthorizedOrNotFound", "x"), s.AUTH),
            (svc_err(400, "InvalidParameter", "bad image"), s.CONFIG),
            (svc_err(503, "ServiceUnavailable", "x"), s.TRANSIENT),
            (svc_err(500, "InternalError", "Internal error"), s.TRANSIENT),
            (svc_err(409, "IncorrectState", "x"), s.TRANSIENT),
            (requests.exceptions.ConnectTimeout(), s.TRANSIENT),
            (requests.exceptions.ConnectionError(), s.TRANSIENT),
            (ValueError("x"), None),
        ]
        for err, want in cases:
            with self.subTest(err=repr(err)):
                self.assertEqual(s.classify(err), want)

    def test_backoff_grows_and_caps(self):
        for n, lo, hi in [(1, 30, 60), (2, 60, 120), (3, 120, 240), (10, 150, 300)]:
            for _ in range(50):
                d = s.backoff_delay(n, 60, 300)
                self.assertGreaterEqual(d, lo)
                self.assertLessEqual(d, hi)

    def test_redaction(self):
        text = (f"ocid1.instance.oc1.ap-mumbai-1.abc 10.0.0.1 me@x.com {AD1} "
                f"{':'.join(['ab'] * 16)} https://iaas.x/ {FAKE_KEY}")
        out = s.redact(text)
        for leak in ("abc", "10.0.0.1", "me@x.com", "Abcd", "MIIfake", "iaas"):
            self.assertNotIn(leak, out)
        self.assertIn("AD-1", out)


class TestProvision(Base):
    def test_success_first_try(self):
        c = cfg()
        cl = make_clients(["ok"])
        self.assertEqual(s.provision(c, cl), "created")
        self.assertEqual(cl.compute.launch_instance.call_count, 1)
        kw = cl.compute.launch_instance.call_args.kwargs
        self.assertTrue(kw["opc_retry_token"])
        self.email.assert_called_once()

    def test_capacity_then_success(self):
        c = cfg(RUN_MINUTES="10")
        cl = make_clients([CAP(), CAP(), CAP(), "ok"])
        self.assertEqual(s.provision(c, cl), "created")
        self.assertEqual(cl.compute.launch_instance.call_count, 4)
        # gap between sizes (3s) and one jittered wait (~60s +/-20%) between attempts
        self.assertIn(3, self.clock.sleeps)
        self.assertTrue(any(48 <= x <= 72 for x in self.clock.sleeps))

    def test_capacity_until_window_ends(self):
        c = cfg(RUN_MINUTES="5")
        cl = make_clients([CAP()] * 1000)
        self.assertEqual(s.provision(c, cl), "no_capacity")
        n = cl.compute.launch_instance.call_count
        self.assertTrue(4 <= n <= 14, n)  # ~5 attempts x 2 sizes, never exceeds the window
        self.assertLessEqual(sum(self.clock.sleeps), 5 * 60)
        self.email.assert_not_called()

    def test_capacity_tokens_are_fresh(self):
        c = cfg(RUN_MINUTES="3", SHAPE_CONFIGS="2:12")
        cl = make_clients([CAP()] * 100)
        s.provision(c, cl)
        tokens = [ca.kwargs["opc_retry_token"] for ca in cl.compute.launch_instance.call_args_list]
        self.assertEqual(len(tokens), len(set(tokens)))

    def test_existing_instance_prevents_launch(self):
        c = cfg()
        cl = make_clients(["ok"], instances_seq=[[NS(id="ocid1.instance.old", lifecycle_state="RUNNING")]])
        self.assertEqual(s.provision(c, cl), "exists")
        cl.compute.launch_instance.assert_not_called()

    def test_terminated_instance_is_ignored(self):
        c = cfg()
        cl = make_clients(["ok"], instances_seq=[[NS(id="ocid1.instance.old", lifecycle_state="TERMINATED")]])
        self.assertEqual(s.provision(c, cl), "created")

    def test_ambiguous_error_reuses_token_and_detects_instance(self):
        # The launch times out client-side but the instance was created server-side.
        c = cfg(SHAPE_CONFIGS="2:12")
        cl = make_clients([requests.exceptions.ReadTimeout()],
                          instances_seq=[[], [NS(id="ocid1.instance.new", lifecycle_state="PROVISIONING")]],
                          states=("PROVISIONING", "RUNNING"))
        self.assertEqual(s.provision(c, cl), "created")
        self.assertEqual(cl.compute.launch_instance.call_count, 1)  # no second launch

    def test_transient_retry_reuses_token(self):
        c = cfg(SHAPE_CONFIGS="2:12", RUN_MINUTES="30")
        cl = make_clients([svc_err(503, "ServiceUnavailable"), "ok"])
        self.assertEqual(s.provision(c, cl), "created")
        t = [ca.kwargs["opc_retry_token"] for ca in cl.compute.launch_instance.call_args_list]
        self.assertEqual(t[0], t[1])

    def test_rate_limit_backs_off_exponentially(self):
        c = cfg(SHAPE_CONFIGS="2:12", RUN_MINUTES="60", MAX_TRANSIENT_ERRORS="4")
        cl = make_clients([svc_err(429, "TooManyRequests")] * 10)
        self.assertEqual(s.provision(c, cl), "transient_error")
        self.assertEqual(cl.compute.launch_instance.call_count, 4)
        waits = [x for x in self.clock.sleeps if x > 5]
        self.assertEqual(len(waits), 3)
        self.assertTrue(30 <= waits[0] <= 60 and 60 <= waits[1] <= 120 and 120 <= waits[2] <= 240, waits)

    def test_limit_on_big_size_then_small_fits(self):
        c = cfg()
        cl = make_clients([LIMIT(), "ok"])
        self.assertEqual(s.provision(c, cl), "created")
        details = cl.compute.launch_instance.call_args.args[0]
        self.assertEqual(details.shape_config.ocpus, 1.0)

    def test_limit_on_all_sizes_stops(self):
        c = cfg()
        cl = make_clients([LIMIT(), LIMIT()])
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertEqual(ctx.exception.result, "limit_exceeded")

    def test_auth_failure_stops_before_launch(self):
        c = cfg()
        cl = make_clients(["ok"])
        cl.identity.list_region_subscriptions.side_effect = svc_err(401, "NotAuthenticated", "x")
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertEqual(ctx.exception.result, "auth_error")
        cl.compute.launch_instance.assert_not_called()

    def test_launch_404_is_auth_error(self):
        c = cfg()
        cl = make_clients([svc_err(404, "NotAuthorizedOrNotFound", "x")])
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertEqual(ctx.exception.result, "auth_error")

    def test_invalid_parameter_is_config_error(self):
        c = cfg()
        cl = make_clients([svc_err(400, "InvalidParameter", "bad shape")])
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertEqual(ctx.exception.result, "config_error")

    def test_non_home_region_blocked(self):
        c = cfg()
        cl = make_clients(["ok"], home="ap-hyderabad-1")
        cl.identity.list_region_subscriptions.return_value = NS(data=[
            NS(region_name="ap-hyderabad-1", is_home_region=True),
            NS(region_name="ap-mumbai-1", is_home_region=False)])
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertEqual(ctx.exception.result, "config_error")
        cl.compute.launch_instance.assert_not_called()

    def test_unsubscribed_region(self):
        c = cfg()
        cl = make_clients(["ok"], home="eu-frankfurt-1")
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertIn("not subscribed", ctx.exception.message)

    def test_tries_every_ad(self):
        c = cfg(SHAPE_CONFIGS="2:12")
        cl = make_clients([CAP(), "ok"], ads=(AD1, AD2))
        self.assertEqual(s.provision(c, cl), "created")
        ads = [ca.args[0].availability_domain for ca in cl.compute.launch_instance.call_args_list]
        self.assertEqual(ads, [AD1, AD2])

    def test_unknown_ad_rejected(self):
        c = cfg(OCI_AVAILABILITY_DOMAIN="AD-3")
        cl = make_clients(["ok"])
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertEqual(ctx.exception.result, "config_error")

    def test_terminated_after_launch_keeps_trying(self):
        c = cfg(SHAPE_CONFIGS="2:12", RUN_MINUTES="10")
        cl = make_clients(["ok", "ok"], states=("TERMINATED", "RUNNING"))
        self.assertEqual(s.provision(c, cl), "created")
        self.assertEqual(cl.compute.launch_instance.call_count, 2)

    def test_still_provisioning_counts_as_created(self):
        c = cfg(LAUNCH_WAIT_SECONDS="60")
        cl = make_clients(["ok"], states=("PROVISIONING",))
        self.assertEqual(s.provision(c, cl), "created")

    def test_dry_run_never_launches(self):
        c = cfg(DRY_RUN="true")
        cl = make_clients(["ok"])
        self.assertEqual(s.provision(c, cl), "dry_run_ok")
        cl.compute.launch_instance.assert_not_called()
        self.email.assert_not_called()

    def test_no_public_subnet(self):
        c = cfg()
        cl = make_clients(["ok"])
        cl.network.get_route_table.return_value = NS(data=NS(route_rules=[]))
        with self.assertRaises(s.Outcome) as ctx:
            s.provision(c, cl)
        self.assertEqual(ctx.exception.result, "config_error")

    def test_logs_contain_no_secrets(self):
        c = cfg()
        cl = make_clients([CAP(), "ok"])
        s.provision(c, cl)
        out = self.out.getvalue()
        for leak in ("ocid1.instance.new", "ocid1.subnet.x", "Abcd:", "MIIfake", BASE_ENV["OCI_FINGERPRINT"]):
            self.assertNotIn(leak, out)
        self.assertIn("attempt=1", out)
        self.assertIn("status=500", out)
        self.assertIn("category=capacity", out)


class TestRealSdkObjects(unittest.TestCase):
    """Build real SDK clients with a throwaway key (no network calls)."""

    def test_make_clients_accepts_kwargs(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        clients = s.make_clients(cfg(OCI_PRIVATE_KEY=key))
        self.assertEqual(clients.compute.base_client.timeout, (10, 60))
        self.assertIsNotNone(clients.limits)

    def test_corrupt_key_is_config_error(self):
        with self.assertRaises(s.ConfigError):
            s.make_clients(cfg())  # FAKE_KEY is not a parseable key


class TestMain(Base):
    def run_main(self, env, clients=None):
        with tempfile.TemporaryDirectory() as d:
            outp, summ = os.path.join(d, "out"), os.path.join(d, "sum")
            genv = {"GITHUB_OUTPUT": outp, "GITHUB_STEP_SUMMARY": summ, "GITHUB_ACTIONS": "true",
                    "GITHUB_RUN_ID": "123"}
            with mock.patch.dict(os.environ, genv, clear=False), \
                    mock.patch.object(s, "make_clients", return_value=clients or make_clients(["ok"])):
                code = s.main(env)
            with open(outp) as fh:
                outputs = dict(line.split("=", 1) for line in fh.read().split())
            with open(summ) as fh:
                return code, outputs, fh.read()

    def test_missing_config_exit_2(self):
        code, out, summary = self.run_main({})
        self.assertEqual(code, 2)
        self.assertEqual(out, {"result": "config_error", "done": "false"})
        self.assertIn("config_error", summary)
        self.assertIn("::error::", self.out.getvalue())

    def test_success_sets_done(self):
        code, out, _ = self.run_main(dict(BASE_ENV))
        self.assertEqual((code, out["result"], out["done"]), (0, "created", "true"))

    def test_no_capacity_exit_0_not_done(self):
        code, out, _ = self.run_main({**BASE_ENV, "RUN_MINUTES": "1"}, make_clients([CAP()] * 100))
        self.assertEqual((code, out["result"], out["done"]), (0, "no_capacity", "false"))

    def test_dry_run_with_existing_does_not_disable(self):
        cl = make_clients(["ok"], instances_seq=[[NS(id="ocid1.instance.old", lifecycle_state="RUNNING")]])
        code, out, _ = self.run_main({**BASE_ENV, "DRY_RUN": "true"}, cl)
        self.assertEqual((code, out["result"], out["done"]), (0, "exists", "false"))

    def test_auth_error_exit_2(self):
        cl = make_clients(["ok"])
        cl.identity.list_region_subscriptions.side_effect = svc_err(401, "NotAuthenticated", "x")
        code, out, _ = self.run_main(dict(BASE_ENV), cl)
        self.assertEqual((code, out["result"]), (2, "auth_error"))

    def test_transient_during_setup_exit_0(self):
        cl = make_clients(["ok"])
        cl.identity.list_availability_domains.side_effect = requests.exceptions.ConnectionError("down")
        code, out, _ = self.run_main(dict(BASE_ENV), cl)
        self.assertEqual((code, out["result"]), (0, "transient_error"))
        self.assertIn("::warning::", self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
