"""Fail-closed OCI A1 launcher. Importing this module performs no I/O."""
import argparse
import json
import os
import base64
import re
import uuid
from types import SimpleNamespace


class GuardError(Exception):
    """Contains only a static, publishable reason code."""


def validate_config(config):
    ids = {"OCI_CLI_USER": "user", "OCI_CLI_TENANCY": "tenancy",
           "OCI_COMPARTMENT_ID": "(?:compartment|tenancy)",
           "OCI_SUBNET_ID": "subnet", "IMAGE_ID": "image"}
    for name, kind in ids.items():
        if not re.fullmatch(r"ocid1\." + kind + r"\.oc[0-9]+\.[a-z0-9-]*\.[a-z0-9]+", config[name]):
            raise GuardError("invalid_configuration")
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}", config["OCI_CLI_FINGERPRINT"]):
        raise GuardError("invalid_configuration")
    if not re.fullmatch(r"[a-z]{2}-[a-z0-9-]+-[0-9]+", config["OCI_CLI_REGION"]):
        raise GuardError("invalid_configuration")
    if not re.fullmatch(r"[A-Za-z0-9]+:[A-Z0-9-]+-AD-[0-9]+", config["AD_NAME"]):
        raise GuardError("invalid_configuration")
    key = config["SSH_PUBLIC_KEY"]
    if "\n" in key or "\r" in key:
        raise GuardError("invalid_configuration")
    parts = key.split()
    try:
        if len(parts) < 2 or parts[0] not in ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"):
            raise ValueError()
        blob = base64.b64decode(parts[1], validate=True)
        length = int.from_bytes(blob[:4], "big")
        if blob[4:4 + length] != parts[0].encode() or len(blob) <= 4 + length:
            raise ValueError()
    except (ValueError, UnicodeError):
        raise GuardError("invalid_configuration") from None


def all_pages(method, *args, **kwargs):
    """Do not accept partial inventories or looping pagination tokens."""
    items, seen = [], set()
    while True:
        response = method(*args, **kwargs)
        items.extend(response.data)
        token = response.headers.get("opc-next-page")
        if not token:
            return items
        if token in seen:
            raise GuardError("invalid_inventory")
        seen.add(token)
        kwargs["page"] = token


def compartments_in_tenancy(clients, tenancy):
    found = [tenancy]
    children = all_pages(clients.identity.list_compartments, tenancy,
                         access_level="ANY", compartment_id_in_subtree=True,
                         lifecycle_state="ACTIVE")
    for child in children:
        if child.lifecycle_state != "ACTIVE":
            continue
        if child.id in found:
            raise GuardError("invalid_inventory")
        detail = clients.identity.get_compartment(child.id).data
        if detail.id != child.id or detail.lifecycle_state != "ACTIVE":
            raise GuardError("invalid_inventory")
        found.append(child.id)
    return found


def result(status, stop, reason, instance_id=None):
    return dict(status=status, stop=stop, instance_id=instance_id, reason=reason)


def make_clients(config):
    # Never consult ~/.oci/config or write a private key to disk.
    import oci
    sdk_config = {name: config[env_name] for name, env_name in {
        "user": "OCI_CLI_USER", "tenancy": "OCI_CLI_TENANCY",
        "fingerprint": "OCI_CLI_FINGERPRINT", "key_content": "OCI_CLI_KEY_CONTENT",
        "region": "OCI_CLI_REGION"}.items()}
    oci.config.validate_config(sdk_config)
    no_retry = oci.retry.NoneRetryStrategy()
    options = dict(timeout=(10, 60), retry_strategy=no_retry)
    return SimpleNamespace(
        identity=oci.identity.IdentityClient(sdk_config, **options),
        compute=oci.core.ComputeClient(sdk_config, **options),
        block=oci.core.BlockstorageClient(sdk_config, **options),
        network=oci.core.VirtualNetworkClient(sdk_config, **options),
        model=lambda name, **kwargs: getattr(oci.core.models, name)(**kwargs),
        no_retry=no_retry, service_error=oci.exceptions.ServiceError)


def main(argv=None, environ=None, client_factory=None):
    env = os.environ if environ is None else environ
    outcome = result("error", True, "invalid_configuration")
    code = 1
    phase, clients = "preflight", None
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--check-only", action="store_true")
        args = parser.parse_args(argv)
        required = ("OCI_CLI_USER", "OCI_CLI_TENANCY", "OCI_CLI_FINGERPRINT",
                    "OCI_CLI_KEY_CONTENT", "OCI_CLI_REGION", "OCI_COMPARTMENT_ID",
                    "OCI_SUBNET_ID", "IMAGE_ID", "AD_NAME", "SSH_PUBLIC_KEY")
        if not all(env.get(name, "").strip() for name in required):
            return code
        config = {name: env[name] for name in required}
        validate_config(config)
        clients = (client_factory or make_clients)(config)
        tenancy = config["OCI_CLI_TENANCY"]
        home_key = clients.identity.get_tenancy(tenancy).data.home_region_key
        regions = clients.identity.list_region_subscriptions(tenancy).data
        homes = [region for region in regions if region.region_key == home_key]
        if len(homes) != 1 or homes[0].region_name != config["OCI_CLI_REGION"] or homes[0].status != "READY":
            raise GuardError("home_region_mismatch")
        compartments = compartments_in_tenancy(clients, tenancy)
        if config["OCI_COMPARTMENT_ID"] not in compartments:
            raise GuardError("unknown_compartment")
        ads = [ad.name for ad in all_pages(clients.identity.list_availability_domains, tenancy)]
        if config["AD_NAME"] not in ads or len(ads) != len(set(ads)):
            raise GuardError("unknown_availability_domain")
        existing = []
        for compartment in compartments:
            for instance in all_pages(clients.compute.list_instances, compartment):
                if instance.shape == "VM.Standard.A1.Flex" and instance.lifecycle_state != "TERMINATED":
                    existing.append(instance.id)
        if existing:
            outcome, code = result("existing", True, "a1_already_exists", existing[0]), 0
            return code
        total_gb = 0
        for compartment in compartments:
            volumes = all_pages(clients.block.list_volumes, compartment_id=compartment)
            for ad in ads:
                volumes.extend(all_pages(clients.block.list_boot_volumes,
                                         availability_domain=ad, compartment_id=compartment))
            for volume in volumes:
                if volume.lifecycle_state != "TERMINATED":
                    size = volume.size_in_gbs
                    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                        raise GuardError("invalid_inventory")
                    total_gb += size
        if total_gb + 50 > 200:
            raise GuardError("storage_cap_exceeded")
        subnet = clients.network.get_subnet(config["OCI_SUBNET_ID"]).data
        if (subnet.id != config["OCI_SUBNET_ID"] or subnet.lifecycle_state != "AVAILABLE"
                or subnet.prohibit_public_ip_on_vnic is not False
                or subnet.compartment_id not in compartments
                or subnet.availability_domain not in (None, config["AD_NAME"])):
            raise GuardError("invalid_subnet")
        image = clients.compute.get_image(config["IMAGE_ID"]).data
        if (image.id != config["IMAGE_ID"] or image.lifecycle_state != "AVAILABLE"
                or image.compartment_id not in compartments
                or image.operating_system != "Debian"
                or image.operating_system_version != "13"
                or not re.search(r"(?:^|[-_])(?:arm64|aarch64)(?:[-_]|$)", image.display_name or "")):
            raise GuardError("invalid_image")
        compatible = clients.compute.get_image_shape_compatibility_entry(image.id, "VM.Standard.A1.Flex").data
        if compatible.shape != "VM.Standard.A1.Flex":
            raise GuardError("image_shape_incompatible")
        if args.check_only:
            outcome, code = result("checked", True, "preflight_passed"), 0
            return code
        model = clients.model
        payload = model("LaunchInstanceDetails",
            compartment_id=config["OCI_COMPARTMENT_ID"],
            availability_domain=config["AD_NAME"],
            display_name="oci-osaka-arm", shape="VM.Standard.A1.Flex",
            shape_config=model("LaunchInstanceShapeConfigDetails", ocpus=2, memory_in_gbs=12),
            source_details=model("InstanceSourceViaImageDetails", source_type="image",
                image_id=config["IMAGE_ID"], boot_volume_size_in_gbs=50, boot_volume_vpus_per_gb=10),
            create_vnic_details=model("CreateVnicDetails", subnet_id=config["OCI_SUBNET_ID"], assign_public_ip=True),
            metadata={"ssh_authorized_keys": config["SSH_PUBLIC_KEY"]})
        token = uuid.uuid5(uuid.NAMESPACE_URL, tenancy + ":" + config["OCI_CLI_REGION"] + ":oci-osaka-arm").hex
        phase = "launch"
        launched = clients.compute.launch_instance(payload, retry_strategy=clients.no_retry, opc_retry_token=token).data
        phase = "verify"
        verified = clients.compute.get_instance(launched.id).data
        if (verified.id != launched.id or verified.shape != "VM.Standard.A1.Flex"
                or verified.compartment_id != config["OCI_COMPARTMENT_ID"]
                or verified.availability_domain != config["AD_NAME"]
                or verified.display_name != "oci-osaka-arm"
                or verified.lifecycle_state not in ("PROVISIONING", "STARTING", "RUNNING")
                or verified.shape_config.ocpus != 2 or verified.shape_config.memory_in_gbs != 12):
            raise GuardError("launch_verification_failed")
        outcome, code = result("created", True, "launch_verified", verified.id), 0
    except Exception as exc:
        if clients is not None and phase != "verify" and isinstance(exc, clients.service_error) and exc.status == 429:
            outcome, code = result("throttled", False, "rate_limited"), 0
        elif phase == "launch" and isinstance(exc, clients.service_error) and exc.status == 500 and "out of host capacity" in str(exc.message).lower():
            outcome, code = result("capacity", False, "out_of_host_capacity"), 0
        elif phase == "verify":
            outcome = result("uncertain", True, "launch_verification_failed")
        elif phase == "launch" and (not isinstance(exc, clients.service_error) or exc.status >= 500):
            outcome = result("uncertain", True, "launch_outcome_unknown")
        elif isinstance(exc, GuardError):
            outcome = result("error", True, str(exc))
        else:
            outcome = result("error", True, "oci_request_failed")
    finally:
        if env.get("GITHUB_OUTPUT"):
            with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
                stream.write(f"stop={str(outcome['stop']).lower()}\nstatus={outcome['status']}\n")
        print(json.dumps(outcome, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
