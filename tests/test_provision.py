"""Offline contract tests; fake only the external OCI boundary."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]


class EntrypointTests(unittest.TestCase):
    def test_missing_configuration_fails_closed_in_real_process(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            process = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "provision.py")],
                cwd=directory, env={"GITHUB_OUTPUT": str(output)},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(process.returncode, 1, process.stderr)
            self.assertEqual(json.loads(process.stdout), {
                "status": "error", "stop": True, "instance_id": None,
                "reason": "invalid_configuration",
            })
            self.assertEqual(output.read_text(), "stop=true\nstatus=error\n")
            self.assertEqual(process.stderr, "")


def valid_env():
    import base64
    import struct
    kind = b"ssh-ed25519"
    blob = struct.pack(">I", len(kind)) + kind + struct.pack(">I", 32) + bytes(32)
    return {
        "OCI_CLI_USER": "ocid1.user.oc1..testuser",
        "OCI_CLI_TENANCY": "ocid1.tenancy.oc1..testtenancy",
        "OCI_CLI_FINGERPRINT": ":".join(["ab"] * 16),
        "OCI_CLI_KEY_CONTENT": "test-private-key-never-print",
        "OCI_CLI_REGION": "ap-osaka-1",
        "OCI_COMPARTMENT_ID": "ocid1.tenancy.oc1..testtenancy",
        "OCI_SUBNET_ID": "ocid1.subnet.oc1.ap-osaka-1.testsubnet",
        "IMAGE_ID": "ocid1.image.oc1.ap-osaka-1.testimage",
        "AD_NAME": "test:AP-OSAKA-1-AD-1",
        "SSH_PUBLIC_KEY": "ssh-ed25519 " + base64.b64encode(blob).decode(),
    }


class ServiceFailure(Exception):
    def __init__(self, status, message, code="test"):
        self.status, self.message, self.code = status, message, code
        super().__init__(message)


class FakeService:
    def __init__(self, owner, name):
        self.owner, self.name = owner, name

    def __getattr__(self, method):
        def call(*args, **kwargs):
            key = (self.name, method)
            self.owner.calls.append((key, args, kwargs))
            value = self.owner.routes[key]
            if callable(value):
                value = value(*args, **kwargs)
            if isinstance(value, Exception):
                raise value
            if hasattr(value, "headers"):
                return value
            return NS(data=value, headers={})
        return call


class FakeBlockService(FakeService):
    # Match the SDK: these operations accept no positional inventory arguments.
    def list_volumes(self, **kwargs):
        return super().__getattr__("list_volumes")(**kwargs)

    def list_boot_volumes(self, **kwargs):
        return super().__getattr__("list_boot_volumes")(**kwargs)


class FakeClients:
    def __init__(self):
        env = valid_env()
        self.calls = []
        self.no_retry = object()
        self.service_error = ServiceFailure
        self.model = lambda name, **kwargs: NS(**kwargs)
        for name in ("identity", "compute", "block", "network"):
            setattr(self, name, FakeService(self, name))
        self.block = FakeBlockService(self, "block")
        self.routes = {
            ("identity", "get_tenancy"): NS(id=env["OCI_CLI_TENANCY"], home_region_key="KIX"),
            ("identity", "list_region_subscriptions"): [NS(region_key="KIX", region_name="ap-osaka-1", status="READY")],
            ("identity", "list_compartments"): [],
            ("identity", "list_availability_domains"): [NS(name=env["AD_NAME"]), NS(name="test:AP-OSAKA-1-AD-2")],
            ("compute", "list_instances"): [],
            ("block", "list_volumes"): [],
            ("block", "list_boot_volumes"): [],
            ("network", "get_subnet"): NS(id=env["OCI_SUBNET_ID"], compartment_id=env["OCI_CLI_TENANCY"], lifecycle_state="AVAILABLE", prohibit_public_ip_on_vnic=False, availability_domain=None),
            ("compute", "get_image_shape_compatibility_entry"): NS(shape="VM.Standard.A1.Flex"),
            ("compute", "get_image"): NS(id=env["IMAGE_ID"], lifecycle_state="AVAILABLE", operating_system="Debian", operating_system_version="13", display_name="debian-13-arm64", compartment_id=env["OCI_CLI_TENANCY"]),
            ("compute", "launch_instance"): NS(id="ocid1.instance.oc1.ap-osaka-1.created"),
            ("compute", "get_instance"): NS(id="ocid1.instance.oc1.ap-osaka-1.created", shape="VM.Standard.A1.Flex", compartment_id=env["OCI_COMPARTMENT_ID"], availability_domain=env["AD_NAME"], display_name="oci-osaka-arm", lifecycle_state="PROVISIONING", shape_config=NS(ocpus=2, memory_in_gbs=12)),
        }

    def calls_for(self, service, method):
        return [(args, kwargs) for key, args, kwargs in self.calls if key == (service, method)]


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        from scripts import provision
        self.provision = provision
        self.env, self.clients = valid_env(), FakeClients()

    def invoke(self, check=True, factory=None):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            self.env["GITHUB_OUTPUT"] = str(output)
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                code = self.provision.main(["--check-only"] if check else [], self.env, None if factory == "default" else factory or (lambda config: self.clients))
            outcome = json.loads(stream.getvalue())
            self.assertEqual(set(outcome), {"status", "stop", "reason", "instance_id"})
            self.assertEqual(output.read_text(), f"stop={str(outcome['stop']).lower()}\nstatus={outcome['status']}\n")
            self.assertNotIn("test-private", stream.getvalue())
            return code, outcome

    def assert_blocked(self, reason=None):
        code, outcome = self.invoke()
        self.assertEqual(code, 1)
        self.assertTrue(outcome["stop"])
        if reason:
            self.assertEqual(outcome["reason"], reason)
        self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])
        return outcome

    def test_valid_check_only_never_launches(self):
        code, outcome = self.invoke()
        self.assertEqual((code, outcome["status"], outcome["stop"]), (0, "checked", True))
        self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])

    def test_storage_inventory_uses_sdk_keywords_on_every_page(self):
        compartment = self.env["OCI_CLI_TENANCY"]
        def paginated(**kwargs):
            return NS(data=[], headers={} if kwargs.get("page") else {"opc-next-page": "two"})
        for method in ("list_volumes", "list_boot_volumes"):
            self.clients.routes["block", method] = paginated
        code, outcome = self.invoke()
        self.assertEqual((code, outcome["status"]), (0, "checked"))
        self.assertEqual(self.clients.calls_for("block", "list_volumes"), [
            ((), {"compartment_id": compartment}),
            ((), {"compartment_id": compartment, "page": "two"}),
        ])
        self.assertEqual(self.clients.calls_for("block", "list_boot_volumes"), [
            ((), dict(availability_domain=ad, compartment_id=compartment, **page))
            for ad in (self.env["AD_NAME"], "test:AP-OSAKA-1-AD-2")
            for page in ({}, {"page": "two"})
        ])
        self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])

    def test_installed_sdk_storage_inventory_contract_offline(self):
        try:
            import oci
        except ImportError:
            self.skipTest("OCI SDK not installed")
        from unittest.mock import patch
        requests = []
        def call_api(**kwargs):
            requests.append(kwargs)
            return NS(data=[], headers={} if kwargs["query_params"].get("page") else {"opc-next-page": "two"})
        # Bypass construction/signing entirely; exercise real generated SDK methods
        # through query serialization, stopping at the HTTP transport boundary.
        block = object.__new__(oci.core.BlockstorageClient)
        block.retry_strategy = None
        block.base_client = NS(get_preferred_retry_strategy=lambda **kwargs: None,
                               call_api=call_api)
        self.clients.block = block
        with patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                patch("socket.create_connection", side_effect=AssertionError("network forbidden")):
            code, outcome = self.invoke()
        self.assertEqual((code, outcome["status"]), (0, "checked"))
        compartment = self.env["OCI_CLI_TENANCY"]
        self.assertEqual([(request["resource_path"], request["method"], request["query_params"])
                          for request in requests], [
            ("/volumes", "GET", dict(compartmentId=compartment, **page))
            for page in ({}, {"page": "two"})
        ] + [
            ("/bootVolumes", "GET", dict(availabilityDomain=ad, compartmentId=compartment, **page))
            for ad in (self.env["AD_NAME"], "test:AP-OSAKA-1-AD-2")
            for page in ({}, {"page": "two"})
        ])
        self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])

    def test_malformed_configuration_blocks_before_client_creation(self):
        cases = {
            "OCI_CLI_USER": "not-an-ocid", "OCI_CLI_TENANCY": " ocid1.tenancy.oc1..test",
            "OCI_CLI_FINGERPRINT": "bad", "OCI_CLI_REGION": "ap-osaka-1\n",
            "OCI_COMPARTMENT_ID": "ocid1.image.oc1..bad",
            "OCI_SUBNET_ID": "ocid1.instance.oc1..bad", "IMAGE_ID": "bad",
            "AD_NAME": "bad\nname", "SSH_PUBLIC_KEY": "PRIVATE KEY secret",
        }
        for key, value in cases.items():
            with self.subTest(key=key):
                self.env = valid_env()
                self.env[key] = value
                def forbidden(config):
                    self.fail("invalid input reached client factory")
                code, outcome = self.invoke(factory=forbidden)
                self.assertEqual((code, outcome["reason"], outcome["stop"]), (1, "invalid_configuration", True))

    def test_home_region_must_match_ready_subscription(self):
        for home, regions in [
            ("NRT", [NS(region_key="KIX", region_name="ap-osaka-1", status="READY")]),
            ("KIX", [NS(region_key="KIX", region_name="ap-tokyo-1", status="READY")]),
            ("KIX", [NS(region_key="KIX", region_name="ap-osaka-1", status="IN_PROGRESS")]),
        ]:
            with self.subTest(home=home, regions=regions):
                self.clients.routes["identity", "get_tenancy"].home_region_key = home
                self.clients.routes["identity", "list_region_subscriptions"] = regions
                self.assert_blocked("home_region_mismatch")

    def test_recursively_reads_active_compartments_with_pagination(self):
        root = self.env["OCI_CLI_TENANCY"]
        child, grandchild = "ocid1.compartment.oc1..child", "ocid1.compartment.oc1..grandchild"
        self.env["OCI_COMPARTMENT_ID"] = grandchild
        def compartments(parent, **kwargs):
            self.assertEqual(kwargs["access_level"], "ANY")
            self.assertTrue(kwargs["compartment_id_in_subtree"])
            if parent == root and not kwargs.get("page"):
                return NS(data=[], headers={"opc-next-page": "page2"})
            return [NS(id=child, lifecycle_state="ACTIVE"), NS(id=grandchild, lifecycle_state="ACTIVE")]
        self.clients.routes["identity", "list_compartments"] = compartments
        self.clients.routes["identity", "get_compartment"] = lambda cid: NS(id=cid, lifecycle_state="ACTIVE")
        code, outcome = self.invoke()
        self.assertEqual((code, outcome["status"]), (0, "checked"))
        self.assertEqual([args[0] for args, kw in self.clients.calls_for("identity", "list_compartments")], [root, root])
        self.assertEqual([args[0] for args, kw in self.clients.calls_for("identity", "get_compartment")], [child, grandchild])

    def test_any_inaccessible_inventory_aborts_without_leaking_response(self):
        for method in ("get_tenancy", "list_region_subscriptions", "list_compartments", "get_compartment"):
            with self.subTest(method=method):
                self.clients = FakeClients()
                if method == "get_compartment":
                    self.clients.routes["identity", "list_compartments"] = [NS(id="ocid1.compartment.oc1..child", lifecycle_state="ACTIVE")]
                self.clients.routes["identity", method] = ServiceFailure(403, "private-response-secret")
                self.assert_blocked("oci_request_failed")

    def test_any_nonterminated_a1_in_any_compartment_stops(self):
        root, child = self.env["OCI_CLI_TENANCY"], "ocid1.compartment.oc1..child"
        self.clients.routes["identity", "list_compartments"] = [NS(id=child, lifecycle_state="ACTIVE")]
        self.clients.routes["identity", "get_compartment"] = NS(id=child, lifecycle_state="ACTIVE")
        for state in ("RUNNING", "STOPPED", "TERMINATING", "PROVISIONING", "STARTING", "UNKNOWN"):
            with self.subTest(state=state):
                def instances(cid, **kwargs):
                    self.assertNotIn("lifecycle_state", kwargs)
                    if cid == root:
                        return [NS(id="old", shape="VM.Standard.A1.Flex", lifecycle_state="TERMINATED")]
                    return [NS(id="existing", display_name="another-name", shape="VM.Standard.A1.Flex", lifecycle_state=state)]
                self.clients.routes["compute", "list_instances"] = instances
                code, outcome = self.invoke()
                self.assertEqual((code, outcome["status"], outcome["stop"], outcome["instance_id"]), (0, "existing", True, "existing"))
                self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])
        listed = {args[0] for args, kwargs in self.clients.calls_for("compute", "list_instances")}
        self.assertEqual(listed, {root, child})

    def test_target_ad_must_be_in_account_inventory(self):
        self.clients.routes["identity", "list_availability_domains"] = [NS(name="other:AP-OSAKA-1-AD-1")]
        self.assert_blocked("unknown_availability_domain")

    def test_storage_counts_all_nonterminated_volumes_and_all_ads(self):
        root, child = self.env["OCI_CLI_TENANCY"], "ocid1.compartment.oc1..child"
        self.clients.routes["identity", "list_compartments"] = [NS(id=child, lifecycle_state="ACTIVE")]
        self.clients.routes["identity", "get_compartment"] = NS(id=child, lifecycle_state="ACTIVE")
        self.clients.routes["block", "list_volumes"] = lambda *, compartment_id, **kw: ([NS(size_in_gbs=100, lifecycle_state="AVAILABLE"), NS(size_in_gbs=900, lifecycle_state="TERMINATED")] if compartment_id == root else [NS(size_in_gbs=1, lifecycle_state="TERMINATING")])
        def boot(*, availability_domain, compartment_id, **kwargs):
            return [NS(size_in_gbs=50, lifecycle_state="AVAILABLE")] if compartment_id == child and availability_domain.endswith("AD-2") else []
        self.clients.routes["block", "list_boot_volumes"] = boot
        self.assert_blocked("storage_cap_exceeded")
        self.assertEqual({kw["compartment_id"] for args, kw in self.clients.calls_for("block", "list_volumes")}, {root, child})
        self.assertEqual({(kw["availability_domain"], kw["compartment_id"]) for args, kw in self.clients.calls_for("block", "list_boot_volumes")}, {(ad, cid) for ad in (self.env["AD_NAME"], "test:AP-OSAKA-1-AD-2") for cid in (root, child)})
        self.clients.routes["block", "list_volumes"] = lambda *, compartment_id, **kw: [NS(size_in_gbs=100, lifecycle_state="AVAILABLE")] if compartment_id == root else []
        code, outcome = self.invoke()
        self.assertEqual((code, outcome["status"]), (0, "checked"))

    def test_subnet_must_be_available_public_and_in_known_compartment(self):
        for field, value in (("lifecycle_state", "TERMINATING"), ("prohibit_public_ip_on_vnic", True), ("prohibit_public_ip_on_vnic", None), ("compartment_id", "ocid1.compartment.oc1..foreign"), ("id", "wrong"), ("availability_domain", "other:AP-OSAKA-1-AD-1")):
            with self.subTest(field=field, value=value):
                self.clients = FakeClients()
                setattr(self.clients.routes["network", "get_subnet"], field, value)
                self.assert_blocked("invalid_subnet")

    def test_image_must_be_available_debian_13_arm(self):
        for field, value in (("id", "wrong"), ("lifecycle_state", "DISABLED"), ("operating_system", "Canonical Ubuntu"), ("operating_system", "Oracle Linux"), ("operating_system_version", "12"), ("operating_system_version", "13.1"), ("display_name", "debian-13-x86_64"), ("display_name", "not-aarch64pretend"), ("display_name", "debian-13-arm64evil")):
            with self.subTest(field=field, value=value):
                self.clients = FakeClients()
                setattr(self.clients.routes["compute", "get_image"], field, value)
                self.assert_blocked("invalid_image")

    def test_launch_once_uses_strict_payload_and_exact_readback(self):
        import uuid
        code, outcome = self.invoke(check=False)
        self.assertEqual((code, outcome["status"], outcome["stop"]), (0, "created", True))
        self.assertEqual(outcome["instance_id"], "ocid1.instance.oc1.ap-osaka-1.created")
        calls = self.clients.calls_for("compute", "launch_instance")
        self.assertEqual(len(calls), 1)
        (payload,), kwargs = calls[0]
        self.assertEqual(payload.shape, "VM.Standard.A1.Flex")
        self.assertEqual((payload.shape_config.ocpus, payload.shape_config.memory_in_gbs), (2, 12))
        self.assertEqual(payload.display_name, "oci-osaka-arm")
        self.assertEqual(payload.compartment_id, self.env["OCI_COMPARTMENT_ID"])
        self.assertEqual(payload.availability_domain, self.env["AD_NAME"])
        self.assertEqual(payload.metadata, {"ssh_authorized_keys": self.env["SSH_PUBLIC_KEY"]})
        self.assertEqual(vars(payload.source_details), {"source_type": "image", "image_id": self.env["IMAGE_ID"], "boot_volume_size_in_gbs": 50, "boot_volume_vpus_per_gb": 10})
        self.assertEqual(vars(payload.create_vnic_details), {"subnet_id": self.env["OCI_SUBNET_ID"], "assign_public_ip": True})
        self.assertIs(kwargs["retry_strategy"], self.clients.no_retry)
        self.assertEqual(kwargs["opc_retry_token"], uuid.uuid5(uuid.NAMESPACE_URL, self.env["OCI_CLI_TENANCY"] + ":ap-osaka-1:oci-osaka-arm").hex)
        self.assertEqual(self.clients.calls_for("compute", "get_instance"), [((outcome["instance_id"],), {})])

    def test_only_definite_capacity_or_429_remains_scheduled(self):
        for failure, expected in ((ServiceFailure(500, "Out of host capacity."), "capacity"), (ServiceFailure(429, "Too many requests"), "throttled")):
            with self.subTest(expected=expected):
                self.clients = FakeClients()
                self.clients.routes["compute", "launch_instance"] = failure
                code, outcome = self.invoke(check=False)
                self.assertEqual((code, outcome["status"], outcome["stop"]), (0, expected, False))
                self.assertIsNone(outcome["instance_id"])
                self.assertEqual(len(self.clients.calls_for("compute", "launch_instance")), 1)
                self.assertEqual(self.clients.calls_for("compute", "get_instance"), [])

    def test_ambiguous_launch_or_readback_never_retries(self):
        cases = [("launch_instance", TimeoutError("private-response")),
                 ("launch_instance", ServiceFailure(500, "Internal error")),
                 ("launch_instance", ServiceFailure(401, "Unauthorized")),
                 ("launch_instance", ServiceFailure(400, "Quota exceeded")),
                 ("get_instance", ServiceFailure(429, "Too many requests")),
                 ("get_instance", TimeoutError("private-response")),
                 ("get_instance", NS(id="wrong"))]
        for method, response in cases:
            with self.subTest(method=method, response=type(response).__name__):
                self.clients = FakeClients()
                self.clients.routes["compute", method] = response
                code, outcome = self.invoke(check=False)
                self.assertEqual((code, outcome["status"], outcome["stop"]), (1, "uncertain" if method == "get_instance" or not isinstance(response, ServiceFailure) or response.status >= 500 else "error", True))
                self.assertEqual(len(self.clients.calls_for("compute", "launch_instance")), 1)
                self.assertNotIn("private-response", outcome["reason"])

    def test_image_compatibility_must_confirm_a1_shape(self):
        self.clients.routes["compute", "get_image_shape_compatibility_entry"] = NS(shape="VM.Standard.E4.Flex")
        self.assert_blocked("image_shape_incompatible")

    def test_preflight_429_is_safe_to_retry_before_launch(self):
        self.clients.routes["compute", "list_instances"] = ServiceFailure(429, "private-response")
        code, outcome = self.invoke(check=False)
        self.assertEqual((code, outcome["status"], outcome["stop"]), (0, "throttled", False))
        self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])

    def test_default_factory_loads_sdk_lazily_without_credential_files(self):
        from unittest.mock import patch
        configs, constructed = [], []
        def constructor(service):
            def build(config, **kwargs):
                constructed.append((service, dict(config), kwargs))
                return getattr(self.clients, service)
            return build
        sdk = NS(
            config=NS(validate_config=lambda config: configs.append(dict(config))),
            identity=NS(IdentityClient=constructor("identity")),
            core=NS(ComputeClient=constructor("compute"), BlockstorageClient=constructor("block"), VirtualNetworkClient=constructor("network"), models=NS()),
            retry=NS(NoneRetryStrategy=lambda: self.clients.no_retry),
            exceptions=NS(ServiceError=ServiceFailure),
        )
        with patch.dict(sys.modules, {"oci": sdk}):
            code, outcome = self.invoke(factory="default")
        self.assertEqual((code, outcome["status"]), (0, "checked"))
        self.assertEqual(len(configs), 1)
        expected = {name: self.env[env_name] for name, env_name in {
            "user": "OCI_CLI_USER", "tenancy": "OCI_CLI_TENANCY", "fingerprint": "OCI_CLI_FINGERPRINT", "key_content": "OCI_CLI_KEY_CONTENT", "region": "OCI_CLI_REGION"}.items()}
        self.assertEqual(configs[0], expected)
        self.assertEqual({item[0] for item in constructed}, {"identity", "compute", "block", "network"})
        for service, config, kwargs in constructed:
            self.assertEqual(config, expected)
            self.assertEqual(kwargs["timeout"], (10, 60))
            self.assertIs(kwargs["retry_strategy"], self.clients.no_retry)

    def test_capacity_words_in_auth_or_quota_error_do_not_retry(self):
        for status in (400, 401, 403):
            with self.subTest(status=status):
                self.clients = FakeClients()
                self.clients.routes["compute", "launch_instance"] = ServiceFailure(status, "Out of host capacity")
                code, outcome = self.invoke(check=False)
                self.assertEqual((code, outcome["status"], outcome["stop"]), (1, "error", True))

    def test_forbidden_resource_read_at_every_boundary_stops(self):
        methods = [("identity", "list_availability_domains"), ("compute", "list_instances"), ("block", "list_volumes"), ("block", "list_boot_volumes"), ("network", "get_subnet"), ("compute", "get_image"), ("compute", "get_image_shape_compatibility_entry")]
        for service, method in methods:
            with self.subTest(service=service, method=method):
                self.clients = FakeClients()
                self.clients.routes[service, method] = ServiceFailure(403, "private-response")
                code, outcome = self.invoke(check=False)
                self.assertEqual((code, outcome["status"], outcome["stop"]), (1, "error", True))
                self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])

    def test_factory_exception_before_clients_exist_still_stops(self):
        def broken(config):
            raise RuntimeError("private-response")
        code, outcome = self.invoke(factory=broken)
        self.assertEqual((code, outcome["status"], outcome["stop"]), (1, "error", True))
        self.assertEqual(outcome["reason"], "oci_request_failed")

    def test_pagination_finds_a1_on_later_page(self):
        def instances(cid, **kwargs):
            if not kwargs.get("page"):
                return NS(data=[NS(id="gone", shape="VM.Standard.A1.Flex", lifecycle_state="TERMINATED")], headers={"opc-next-page": "two"})
            return [NS(id="stopped", shape="VM.Standard.A1.Flex", lifecycle_state="STOPPED")]
        self.clients.routes["compute", "list_instances"] = instances
        code, outcome = self.invoke(check=False)
        self.assertEqual((code, outcome["status"], outcome["instance_id"]), (0, "existing", "stopped"))
        self.assertEqual(len(self.clients.calls_for("compute", "list_instances")), 2)
        self.assertEqual(self.clients.calls_for("compute", "launch_instance"), [])

    def test_paginated_storage_includes_second_page(self):
        def volumes(*, compartment_id, **kwargs):
            if not kwargs.get("page"):
                return NS(data=[NS(size_in_gbs=100, lifecycle_state="AVAILABLE")], headers={"opc-next-page": "two"})
            return [NS(size_in_gbs=51, lifecycle_state="TERMINATING")]
        self.clients.routes["block", "list_volumes"] = volumes
        self.assert_blocked("storage_cap_exceeded")

    def test_repeating_pagination_token_aborts(self):
        self.clients.routes["compute", "list_instances"] = NS(data=[], headers={"opc-next-page": "loop"})
        self.assert_blocked("invalid_inventory")
        self.assertEqual(len(self.clients.calls_for("compute", "list_instances")), 2)

    def test_unknown_target_compartment_aborts(self):
        self.env["OCI_COMPARTMENT_ID"] = "ocid1.compartment.oc1..foreign"
        self.assert_blocked("unknown_compartment")

    def test_separate_known_network_compartment_is_allowed(self):
        child = "ocid1.compartment.oc1..network"
        self.clients.routes["identity", "list_compartments"] = [NS(id=child, lifecycle_state="ACTIVE")]
        self.clients.routes["identity", "get_compartment"] = NS(id=child, lifecycle_state="ACTIVE")
        self.clients.routes["network", "get_subnet"].compartment_id = child
        code, outcome = self.invoke()
        self.assertEqual((code, outcome["status"]), (0, "checked"))

    def test_unknown_storage_size_cannot_evade_cap(self):
        for size in (None, -1, 0, True, "50"):
            with self.subTest(size=size):
                self.clients.routes["block", "list_volumes"] = [NS(size_in_gbs=size, lifecycle_state="AVAILABLE")]
                self.assert_blocked("invalid_inventory")

    def test_readback_must_match_all_requested_instance_attributes(self):
        for field, value in (("shape", "VM.Standard.E4.Flex"), ("compartment_id", "foreign"), ("availability_domain", "other"), ("display_name", "other"), ("lifecycle_state", "TERMINATING"), ("shape_config", NS(ocpus=4, memory_in_gbs=24))):
            with self.subTest(field=field):
                self.clients = FakeClients()
                setattr(self.clients.routes["compute", "get_instance"], field, value)
                code, outcome = self.invoke(check=False)
                self.assertEqual((code, outcome["status"], outcome["stop"]), (1, "uncertain", True))
                self.assertEqual(len(self.clients.calls_for("compute", "launch_instance")), 1)

    def test_terminated_a1_and_other_shapes_do_not_block(self):
        self.clients.routes["compute", "list_instances"] = [NS(id="gone", shape="VM.Standard.A1.Flex", lifecycle_state="TERMINATED"), NS(id="amd", shape="VM.Standard.E2.1.Micro", lifecycle_state="RUNNING")]
        code, outcome = self.invoke(check=False)
        self.assertEqual((code, outcome["status"]), (0, "created"))

    def test_retry_token_is_stable_across_scheduled_runs(self):
        tokens = []
        for _ in range(2):
            self.clients = FakeClients()
            self.clients.routes["compute", "launch_instance"] = ServiceFailure(500, "Out of host capacity")
            self.invoke(check=False)
            tokens.append(self.clients.calls_for("compute", "launch_instance")[0][1]["opc_retry_token"])
        self.assertEqual(tokens[0], tokens[1])

    def test_custom_image_must_belong_to_known_compartment(self):
        for owner in (None, "ocid1.compartment.oc1..foreign"):
            with self.subTest(owner=owner):
                self.clients.routes["compute", "get_image"].compartment_id = owner
                self.assert_blocked("invalid_image")


if __name__ == "__main__":
    unittest.main()
