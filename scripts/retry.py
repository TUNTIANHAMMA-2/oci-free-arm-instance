"""Linux-only, fail-closed OCI retry daemon. Importing performs no I/O."""
import json
import argparse
import contextlib
import io
import os
import re
import signal
from pathlib import Path
import tempfile
import time
import sys
from datetime import datetime, timezone

if __package__:
    from . import provision
    from .notifications import Tracker
else:
    import provision
    from notifications import Tracker


def stamped(outcome):
    return dict(outcome, timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def emit(outcome):
    print(json.dumps(stamped(outcome), sort_keys=True), flush=True)


def persist_stop(state_dir, outcome):
    """Atomic stop marker; file and Linux directory metadata reach durable storage."""
    state_dir = Path(state_dir)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_dir,
                                     prefix=".stopped-", delete=False) as stream:
        temporary = Path(stream.name)
        json.dump(outcome, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(temporary, state_dir / ".stopped.json")
        if sys.platform == "linux":
            descriptor = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


SAFE_REASONS = frozenset({
    "invalid_configuration", "home_region_mismatch", "invalid_inventory",
    "unknown_compartment", "unknown_availability_domain", "a1_already_exists",
    "storage_cap_exceeded", "invalid_subnet", "invalid_image", "image_shape_incompatible",
    "preflight_passed", "launch_verified", "rate_limited", "out_of_host_capacity",
    "launch_verification_failed", "launch_outcome_unknown", "oci_request_failed",
})


def parse_result(code, text):
    body = json.loads(text)
    if (type(code) is not int or type(body) is not dict
            or set(body) != {"status", "stop", "instance_id", "reason"}
            or type(body["stop"]) is not bool
            or not isinstance(body["reason"], str) or body["reason"] not in SAFE_REASONS):
        raise ValueError()
    status, stop, instance = body["status"], body["stop"], body["instance_id"]
    if status in ("capacity", "throttled"):
        valid = code == 0 and not stop and instance is None
    elif status in ("created", "existing"):
        valid = code == 0 and stop and isinstance(instance, str) and re.fullmatch(r"ocid1\.instance\.oc[0-9]+\.[a-z0-9-]+\.[a-z0-9]+", instance)
    elif status == "checked":
        valid = code == 0 and stop and instance is None
    elif status in ("error", "uncertain"):
        valid = code != 0 and stop and instance is None
    else:
        valid = False
    if not valid:
        raise ValueError()
    return body


class Terminated(BaseException):
    """Bypass provision's Exception handler: a possible launch must not repeat."""


@contextlib.contextmanager
def termination_signals():
    def stop(signum, frame):
        raise Terminated()
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


class AlreadyRunning(Exception):
    pass


@contextlib.contextmanager
def daemon_lock(state_dir):
    if sys.platform != "linux":
        raise RuntimeError("linux_required")
    import fcntl
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(state_dir / "runner.lock", "a+b") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning() from None
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def run(state_dir, interval=90, attempt=None, environ=None, monotonic=time.monotonic,
        sleeper=time.sleep, lock_factory=None):
    if type(interval) is not int or interval < 90:
        emit(provision.result("error", True, "invalid_interval"))
        return 1
    state_dir = Path(state_dir)
    environ = dict(os.environ if environ is None else environ)
    environ.pop("GITHUB_OUTPUT", None)
    try:
        with (lock_factory or daemon_lock)(state_dir):
            try:
                with termination_signals():
                    return loop(state_dir, interval, attempt, environ, monotonic, sleeper)
            except BaseException as exc:
                reason = "interrupted" if isinstance(exc, (KeyboardInterrupt, Terminated)) else "attempt_exception"
                record = stamped(provision.result("uncertain", True, reason))
                try:
                    persist_stop(state_dir, record)
                except OSError:
                    emit(provision.result("uncertain", True, "state_write_failed"))
                    return 1
                print(json.dumps(record, sort_keys=True), flush=True)
                try:
                    tracker = Tracker(state_dir, environ)
                    tracker.record(record, increment=False)
                    while not tracker.flush():
                        emit(provision.result("notification_pending", True, "qq_delivery_failed"))
                        sleeper(interval)
                except Exception:
                    emit(provision.result("notification_pending", True, "qq_delivery_unavailable"))
                return 1
    except AlreadyRunning:
        emit(provision.result("error", True, "already_running"))
        return 1
    except (OSError, RuntimeError):
        emit(provision.result("error", True, "runner_unavailable"))
        return 1

def loop(state_dir, interval, attempt, environ, monotonic, sleeper):
    tracker = Tracker(state_dir, environ)
    while True:
        try:
            (state_dir / ".stopped.json").stat()
        except FileNotFoundError:
            pass
        else:
            while not tracker.flush():
                emit(provision.result("notification_pending", True, "qq_delivery_failed"))
                sleeper(interval)
            emit(provision.result("stopped", True, "stop_latch_present"))
            return 0
        started = monotonic()
        persist_stop(state_dir, stamped(provision.result("uncertain", True, "attempt_in_progress")))
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture):
            code = (attempt or provision.main)([], environ=environ)
        try:
            outcome = parse_result(code, capture.getvalue())
        except (ValueError, TypeError, KeyError):
            outcome, code = provision.result("uncertain", True, "invalid_provision_result"), 1
        record = stamped(outcome)
        repeat = code == 0 and outcome["status"] in ("capacity", "throttled") and outcome["stop"] is False
        tracker.record(outcome)
        if not repeat:
            persist_stop(state_dir, record)
        else:
            (state_dir / ".stopped.json").unlink()
        print(json.dumps(record, sort_keys=True), flush=True)
        if not repeat:
            while not tracker.flush():
                emit(provision.result("notification_pending", True, "qq_delivery_failed"))
                sleeper(interval)
            return code
        if not tracker.flush():
            emit(provision.result("notification_pending", False, "qq_delivery_failed"))
        delay = max(0, started + interval - monotonic())
        if delay:
            sleeper(delay)

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/oci-arm-retry"))
    parser.add_argument("--interval", type=int, default=90)
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        emit(provision.result("error", True, "linux_required"))
        return 1
    return run(args.state_dir, interval=args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
