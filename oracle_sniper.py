"""
OCI Always Free instance "sniper".

Keeps trying to launch an Always Free instance (by default VM.Standard.A1.Flex)
until Oracle has capacity, then emails you the details. Designed to run from
GitHub Actions on a cron, but works the same on any Linux box.

SAFE FOR PUBLIC REPOS: GitHub Actions logs of a public repo are public, so this
script never prints OCIDs, IPs, emails or names of your resources. Everything
it logs goes through redact(), and the sensitive details are sent only by email.

All configuration comes from environment variables (see README.md).

Outcome of every run (written to $GITHUB_OUTPUT as `result=` and to the log):

  created          instance launched and RUNNING (or still provisioning)  exit 0, done=true
  exists           a matching instance already exists, nothing launched     exit 0, done=true
  no_capacity      Oracle had no capacity during this run, will retry      exit 0
  transient_error  network / 5xx / throttling kept failing, will retry      exit 0 (warning)
  dry_run_ok       DRY_RUN=true and every pre-flight check passed          exit 0
  limit_exceeded   your tenancy quota for this shape is used up            exit 2
  auth_error       credentials rejected or missing IAM permissions         exit 2
  config_error     invalid / missing settings                              exit 2
"""

import os
import random
import re
import smtplib
import sys
import time
import uuid
from dataclasses import dataclass, field
from email.message import EmailMessage

import oci

try:  # the OCI SDK vendors its own copy of `requests`; network errors come from it
    from oci._vendor.requests.exceptions import RequestException as _NetworkError
except ImportError:  # pragma: no cover - fallback if a future SDK stops vendoring
    try:
        from requests.exceptions import RequestException as _NetworkError
    except ImportError:
        _NetworkError = OSError

# Injectable for tests.
_sleep = time.sleep
_now = time.time

EXIT_OK = 0
EXIT_CONFIG = 2

# --------------------------------------------------------------------------- #
# Redaction - nothing identifying may reach the (public) log
# --------------------------------------------------------------------------- #

_REDACT_PATTERNS = [
    (re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----"), "[private key]"),
    (re.compile(r"ocid1\.[A-Za-z0-9._-]+"), "ocid1.***"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "x.x.x.x"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    (re.compile(r"\b[A-Za-z0-9]{4}:[A-Z]{2}-[A-Z]+-\d-(AD-\d)\b"), r"****:\1"),
    (re.compile(r"(?:[0-9a-f]{2}:){15}[0-9a-f]{2}", re.I), "**:**"),
    (re.compile(r"https?://\S+"), "[url]"),  # SDK errors embed OCIDs in URLs
]


def redact(text):
    text = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def in_github():
    return os.environ.get("GITHUB_ACTIONS") == "true"


def mask(value):
    """Ask GitHub to mask a value we discovered at runtime (belt and braces)."""
    if in_github() and value:
        print(f"::add-mask::{value}", flush=True)


def log(msg, level="INFO", **fields):
    """One line per event: UTC timestamp, level, message, then key=value fields."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    extra = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None and v != "")
    line = f"{ts} {level:<5} {msg}" + (f" | {extra}" if extra else "")
    print(redact(line), flush=True)


def annotate(kind, msg):
    """GitHub ::warning:: / ::error:: annotation (shows on the run summary page)."""
    if in_github():
        print(f"::{kind}::{redact(msg)}", flush=True)


def short_ad(ad):
    """'Uocm:AP-MUMBAI-1-AD-1' -> 'AD-1' (the tenancy prefix is account specific)."""
    m = re.search(r"AD-\d+$", ad or "")
    return m.group(0) if m else "AD-?"


def describe_error(err):
    """Short, safe description of an OCI ServiceError (its str() leaks OCIDs)."""
    return redact(f"HTTP {err.status} {err.code}: {err.message}")


class ConfigError(Exception):
    """Settings are missing or invalid. Not retryable."""


class Outcome(Exception):
    """Ends the run with a result (used to unwind from deep inside the loop)."""

    def __init__(self, result, message=""):
        super().__init__(message)
        self.result = result
        self.message = message


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

_FINGERPRINT_RE = re.compile(r"^(?:[0-9a-f]{2}:){15}[0-9a-f]{2}$", re.I)
_REGION_RE = re.compile(r"^[a-z]+-[a-z]+-\d+$")


def parse_shapes(raw):
    """'2:12,1:6' -> [(2.0, 12.0), (1.0, 6.0)]"""
    shapes = []
    try:
        for part in raw.split(","):
            if part.strip():
                ocpus, mem = part.strip().split(":")
                shapes.append((float(ocpus), float(mem)))
    except ValueError:
        raise ConfigError("SHAPE_CONFIGS must look like '2:12,1:6'") from None
    if not shapes:
        raise ConfigError("SHAPE_CONFIGS is empty")
    if any(o <= 0 or m <= 0 for o, m in shapes):
        raise ConfigError("SHAPE_CONFIGS values must be positive")
    return shapes


def _bool(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    tenancy: str
    user: str
    fingerprint: str
    private_key: str
    region: str
    ssh_public_key: str
    compartment: str
    key_passphrase: str = None
    subnet_id: str = None
    image_id: str = None
    availability_domains: list = field(default_factory=list)  # empty = all ADs
    shape: str = "VM.Standard.A1.Flex"
    shape_configs: list = field(default_factory=lambda: [(2.0, 12.0), (1.0, 6.0)])
    boot_volume_gb: int = 100
    display_name: str = "free-arm-server"
    os_name: str = "Canonical Ubuntu"
    os_version: str = "24.04"
    retry_interval: int = 60
    run_minutes: float = 12
    max_backoff: int = 300
    max_transient_errors: int = 8
    launch_wait_seconds: int = 600
    request_timeout: int = 60
    allow_non_home_region: bool = False
    dry_run: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_user: str = None
    smtp_pass: str = None
    email_to: str = None

    @property
    def is_flex(self):
        return self.shape.endswith(".Flex")

    @property
    def sizes(self):
        # Fixed shapes (e.g. VM.Standard.E2.1.Micro) take no size; try them once per attempt.
        return self.shape_configs if self.is_flex else [(0, 0)]

    def oci_config(self):
        cfg = {
            "user": self.user,
            "tenancy": self.tenancy,
            "fingerprint": self.fingerprint,
            "key_content": self.private_key,
            "region": self.region,
        }
        if self.key_passphrase:
            cfg["pass_phrase"] = self.key_passphrase
        return cfg


def load_config(environ=None):
    """Read and validate every setting. Raises ConfigError listing ALL problems."""
    environ = os.environ if environ is None else environ
    problems = []

    def get(name, default=None):
        value = (environ.get(name) or "").strip()
        return value if value else default

    def required(name):
        value = get(name)
        if not value:
            problems.append(f"missing required setting {name}")
        return value or ""

    def number(name, default, cast=int, minimum=None, maximum=None):
        raw = get(name, str(default))
        try:
            value = cast(raw)
        except ValueError:
            problems.append(f"{name} must be a number (got '{raw}')")
            return default
        if minimum is not None and value < minimum:
            problems.append(f"{name} must be >= {minimum} (got {raw})")
        if maximum is not None and value > maximum:
            problems.append(f"{name} must be <= {maximum} (got {raw})")
        return value

    tenancy = required("OCI_TENANCY_OCID")
    user = required("OCI_USER_OCID")
    fingerprint = required("OCI_FINGERPRINT")
    private_key = required("OCI_PRIVATE_KEY")
    ssh_key = required("SSH_PUBLIC_KEY")

    if tenancy and not tenancy.startswith("ocid1.tenancy."):
        problems.append("OCI_TENANCY_OCID must start with 'ocid1.tenancy.'")
    if user and not user.startswith("ocid1.user."):
        problems.append("OCI_USER_OCID must start with 'ocid1.user.'")
    if fingerprint and not _FINGERPRINT_RE.match(fingerprint):
        problems.append("OCI_FINGERPRINT must look like 'aa:bb:...' (16 hex pairs)")

    # Secrets pasted as a single line with literal "\n" are a very common mistake.
    if private_key and "\\n" in private_key and "\n" not in private_key:
        private_key = private_key.replace("\\n", "\n")
    if private_key and not ("-----BEGIN" in private_key and "PRIVATE KEY-----" in private_key):
        problems.append("OCI_PRIVATE_KEY must be the full .pem contents incl. the "
                        "'-----BEGIN ... PRIVATE KEY-----' and END lines")
    elif private_key:
        private_key = private_key.strip() + "\n"

    if ssh_key and ("PRIVATE KEY" in ssh_key or not ssh_key.startswith(("ssh-", "ecdsa-"))):
        problems.append("SSH_PUBLIC_KEY must be the contents of your .pub file (starts with "
                        "'ssh-rsa' / 'ssh-ed25519'). Never paste a private key here.")

    region = get("OCI_REGION", "ap-mumbai-1")
    if not _REGION_RE.match(region):
        problems.append(f"OCI_REGION '{region}' is not a region identifier like 'ap-mumbai-1'")

    compartment = get("OCI_COMPARTMENT_OCID", tenancy)
    if compartment and not compartment.startswith(("ocid1.compartment.", "ocid1.tenancy.")):
        problems.append("OCI_COMPARTMENT_OCID must be a compartment or tenancy OCID")
    subnet = get("OCI_SUBNET_OCID")
    if subnet and not subnet.startswith("ocid1.subnet."):
        problems.append("OCI_SUBNET_OCID must start with 'ocid1.subnet.'")
    image = get("OCI_IMAGE_OCID")
    if image and not image.startswith("ocid1.image."):
        problems.append("OCI_IMAGE_OCID must start with 'ocid1.image.'")

    ads_raw = get("OCI_AVAILABILITY_DOMAIN", "")
    ads = [] if ads_raw.lower() in ("", "all") else [a.strip() for a in ads_raw.split(",") if a.strip()]

    shape = get("SHAPE", "VM.Standard.A1.Flex")
    try:
        shape_configs = parse_shapes(get("SHAPE_CONFIGS", "2:12,1:6"))
    except ConfigError as exc:
        problems.append(str(exc))
        shape_configs = [(2.0, 12.0)]

    cfg = Config(
        tenancy=tenancy,
        user=user,
        fingerprint=fingerprint,
        private_key=private_key,
        region=region,
        ssh_public_key=ssh_key,
        compartment=compartment,
        key_passphrase=get("OCI_KEY_PASSPHRASE"),
        subnet_id=subnet,
        image_id=image,
        availability_domains=ads,
        shape=shape,
        shape_configs=shape_configs,
        # OCI minimum boot volume is 50 GB; the Always Free block storage total is 200 GB.
        boot_volume_gb=number("BOOT_VOLUME_GB", 100, int, 50, 200),
        display_name=get("DISPLAY_NAME", "free-arm-server"),
        os_name=get("OS_NAME", "Canonical Ubuntu"),
        os_version=get("OS_VERSION", "24.04"),
        retry_interval=number("RETRY_INTERVAL_SECONDS", 60, int, 30),
        run_minutes=number("RUN_MINUTES", 12, float, 0.5),
        max_backoff=number("MAX_BACKOFF_SECONDS", 300, int, 30),
        max_transient_errors=number("MAX_TRANSIENT_ERRORS", 8, int, 1),
        launch_wait_seconds=number("LAUNCH_WAIT_SECONDS", 600, int, 60),
        request_timeout=number("OCI_REQUEST_TIMEOUT_SECONDS", 60, int, 10),
        allow_non_home_region=_bool(get("ALLOW_NON_HOME_REGION", "false")),
        dry_run=_bool(get("DRY_RUN", "false")),
        smtp_host=get("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=number("SMTP_PORT", 465, int, 1, 65535),
        smtp_user=get("SMTP_USER"),
        smtp_pass=get("SMTP_PASS"),
        email_to=get("EMAIL_TO", get("SMTP_USER")),
    )

    if problems:
        raise ConfigError("; ".join(problems))
    try:
        oci.config.validate_config(cfg.oci_config())
    except oci.exceptions.InvalidConfig as err:
        fields_ = err.args[0] if err.args and isinstance(err.args[0], dict) else {}
        raise ConfigError(f"OCI SDK rejected the config, check: {', '.join(fields_) or 'unknown'}") from None
    return cfg


# --------------------------------------------------------------------------- #
# Error classification
# --------------------------------------------------------------------------- #

CAPACITY = "capacity"          # Oracle has no hardware free right now -> retry later
RATE_LIMIT = "rate_limit"      # 429 TooManyRequests -> exponential backoff
TRANSIENT = "transient"        # network, timeouts, 5xx, IncorrectState -> backoff
LIMIT = "limit_exceeded"       # tenancy service limit / quota used up -> config change
AUTH = "auth"                  # bad key / fingerprint / OCIDs / IAM policy -> config change
CONFIG = "config"              # invalid request parameters -> config change

RETRYABLE = {CAPACITY, RATE_LIMIT, TRANSIENT}


def classify(err):
    """Map an exception from the OCI SDK to one of the categories above."""
    if isinstance(err, oci.exceptions.ServiceError):
        status = err.status or 0
        code = err.code or ""
        text = f"{code} {err.message or ''}".lower()
        if status == 429 or code == "TooManyRequests":
            return RATE_LIMIT
        # "Out of host capacity." (500 InternalError), "Out of capacity for shape ..."
        if "capacity" in text:
            return CAPACITY
        if code in ("LimitExceeded", "QuotaExceeded") or "service limit" in text or "quota" in text:
            return LIMIT
        if status in (401, 403) or code in ("NotAuthenticated", "NotAuthorizedOrNotFound",
                                             "NotAuthorized", "SignUpRequired"):
            return AUTH
        if status == 404:
            return AUTH  # OCI answers 404 NotAuthorizedOrNotFound for missing permissions too
        if status == 409 and code == "IncorrectState":
            return TRANSIENT
        if status >= 500 or status == 0:
            return TRANSIENT
        return CONFIG  # 400 InvalidParameter / CannotParseRequest / 409 Conflict ...
    if isinstance(err, (_NetworkError, ConnectionError, TimeoutError)):
        return TRANSIENT
    if isinstance(err, (oci.exceptions.InvalidPrivateKey, oci.exceptions.InvalidConfig)):
        return CONFIG
    return None  # unknown -> caller decides (treated as a bug, not retried blindly)


def error_fields(err):
    if isinstance(err, oci.exceptions.ServiceError):
        return {"status": err.status, "code": err.code}
    return {"status": "n/a", "code": type(err).__name__}


def backoff_delay(n, base, cap):
    """Exponential backoff with 'equal jitter': n=1 -> base..2*base/2 ... capped."""
    exp = min(cap, base * (2 ** max(0, n - 1)))
    return exp / 2 + random.uniform(0, exp / 2)


def jittered(seconds, fraction=0.2):
    """Steady interval +/- 20 % so many users don't hit the API in lockstep."""
    return max(1.0, seconds * random.uniform(1 - fraction, 1 + fraction))


# --------------------------------------------------------------------------- #
# Side effects: email, GitHub outputs
# --------------------------------------------------------------------------- #


def set_github_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def write_step_summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(redact("\n".join(lines)) + "\n")


def send_email(cfg, subject, body):
    if not (cfg.smtp_user and cfg.smtp_pass and cfg.email_to):
        log("Email not configured (SMTP_USER / SMTP_PASS / EMAIL_TO) - skipping email.", "WARN")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.smtp_user
    msg["To"] = cfg.email_to
    msg.set_content(body)
    try:
        if cfg.smtp_port == 465:
            with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=30) as s:
                s.login(cfg.smtp_user, cfg.smtp_pass)
                s.send_message(msg)
        else:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as s:
                s.starttls()
                s.login(cfg.smtp_user, cfg.smtp_pass)
                s.send_message(msg)
        log("Email sent.")
    except Exception as exc:  # never let email failure hide a created instance
        log(f"Email failed: {type(exc).__name__}: {exc}", "WARN")


# --------------------------------------------------------------------------- #
# OCI helpers
# --------------------------------------------------------------------------- #


@dataclass
class Clients:
    identity: object
    compute: object
    network: object
    limits: object = None


def make_clients(cfg):
    kwargs = {
        "timeout": (10, cfg.request_timeout),
        # We do our own retrying/backoff; keep the SDK's circuit breaker out of the way
        # so long runs of 500 "Out of host capacity" never trip it.
        "circuit_breaker_strategy": oci.circuit_breaker.NoCircuitBreakerStrategy(),
    }
    conf = cfg.oci_config()
    try:
        return Clients(
            identity=oci.identity.IdentityClient(conf, **kwargs),
            compute=oci.core.ComputeClient(conf, **kwargs),
            network=oci.core.VirtualNetworkClient(conf, **kwargs),
            limits=oci.limits.LimitsClient(conf, **kwargs),
        )
    except (oci.exceptions.InvalidPrivateKey, oci.exceptions.MissingPrivateKeyPassphrase):
        raise ConfigError("OCI_PRIVATE_KEY could not be loaded (corrupt key, or it needs "
                          "OCI_KEY_PASSPHRASE)") from None
    except ValueError as exc:
        raise ConfigError(f"OCI_PRIVATE_KEY could not be loaded ({type(exc).__name__})") from None


def call_with_retry(cfg, what, fn, *args, **kwargs):
    """Read-only API call with exponential backoff on retryable errors."""
    n = 0
    while True:
        try:
            return fn(*args, **kwargs)
        except Exception as err:  # noqa: BLE001 - classified below
            kind = classify(err)
            if kind not in (RATE_LIMIT, TRANSIENT) or n >= 4:
                raise
            n += 1
            delay = backoff_delay(n, 2, 30)
            log(f"{what} failed, retrying", "WARN", **error_fields(err), category=kind,
                retry=n, next_delay=f"{delay:.0f}s")
            _sleep(delay)


def verify_auth_and_region(cfg, clients):
    """First authenticated call: proves the key works and checks the region."""
    try:
        subs = call_with_retry(cfg, "auth check", clients.identity.list_region_subscriptions,
                               cfg.tenancy).data
    except oci.exceptions.ServiceError as err:
        if err.status == 401:
            raise Outcome("auth_error", "OCI rejected the credentials (401 NotAuthenticated). Check "
                                        "OCI_USER_OCID, OCI_TENANCY_OCID, OCI_FINGERPRINT, that "
                                        "OCI_PRIVATE_KEY matches the API key uploaded for that user, "
                                        "and that OCI_REGION is a region your tenancy is subscribed to.")
        if classify(err) == AUTH:
            log("Credentials accepted, but this user may not list region subscriptions; "
                "home-region check skipped.", "WARN", **error_fields(err))
            return
        raise
    log("Authentication OK.")
    names = {s.region_name: s for s in subs}
    if cfg.region not in names:
        raise Outcome("config_error", f"OCI_REGION '{cfg.region}' is not subscribed by this tenancy. "
                                      f"Subscribed: {', '.join(sorted(names)) or 'none'}")
    home = [s.region_name for s in subs if getattr(s, "is_home_region", False)]
    if home and cfg.region not in home:
        msg = (f"OCI_REGION '{cfg.region}' is not your home region ({home[0]}). Always Free "
               f"compute is only free in the home region; elsewhere it is billed.")
        if not cfg.allow_non_home_region:
            raise Outcome("config_error", msg + " Set ALLOW_NON_HOME_REGION=true to override.")
        log(msg, "WARN")
    else:
        log("Region is the tenancy home region.", region=cfg.region)


def find_existing_instance(cfg, clients):
    instances = call_with_retry(
        cfg, "list instances", oci.pagination.list_call_get_all_results,
        clients.compute.list_instances, compartment_id=cfg.compartment,
        display_name=cfg.display_name,
    ).data
    for inst in instances:
        if inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst
    return None


def pick_availability_domains(cfg, clients):
    available = [a.name for a in call_with_retry(
        cfg, "list availability domains", clients.identity.list_availability_domains,
        compartment_id=cfg.tenancy).data]
    if not available:
        raise Outcome("config_error", "No availability domains found - check OCI_REGION.")
    for ad in available:
        mask(ad)
    if not cfg.availability_domains:
        return available
    chosen = []
    for want in cfg.availability_domains:
        # Accept the full name or just the suffix (e.g. 'AD-2').
        match = [a for a in available if a == want or a.endswith(want)]
        if not match:
            raise Outcome("config_error",
                          f"OCI_AVAILABILITY_DOMAIN '{short_ad(want)}' does not exist in "
                          f"{cfg.region}. Available: {', '.join(short_ad(a) for a in available)}")
        chosen.append(match[0])
    return chosen


def has_internet_route(cfg, clients, route_table_id):
    try:
        rules = call_with_retry(cfg, "get route table", clients.network.get_route_table,
                                route_table_id).data.route_rules or []
    except oci.exceptions.ServiceError:
        return False
    return any(r.network_entity_id and r.network_entity_id.startswith("ocid1.internetgateway")
               and r.destination == "0.0.0.0/0" for r in rules)


def pick_subnet(cfg, clients):
    if cfg.subnet_id:
        return cfg.subnet_id
    subnets = call_with_retry(
        cfg, "list subnets", oci.pagination.list_call_get_all_results,
        clients.network.list_subnets, compartment_id=cfg.compartment, lifecycle_state="AVAILABLE",
    ).data
    public = [s for s in subnets if not s.prohibit_public_ip_on_vnic]
    # A public subnet is only reachable if its route table points at an internet gateway.
    usable = [s for s in public if has_internet_route(cfg, clients, s.route_table_id)]
    if not usable:
        raise Outcome("config_error",
                      "No public subnet with an internet gateway found in the compartment. OCI "
                      "console: Networking > Virtual Cloud Networks > Start VCN Wizard > "
                      "'Create VCN with Internet Connectivity' (or set OCI_SUBNET_OCID).")
    log(f"Internet-connected public subnet found ({len(usable)} available, using the first).")
    return usable[0].id


def pick_image(cfg, clients):
    if cfg.image_id:
        return cfg.image_id
    images = call_with_retry(
        cfg, "list images", clients.compute.list_images,
        compartment_id=cfg.compartment, operating_system=cfg.os_name,
        operating_system_version=cfg.os_version, shape=cfg.shape,
        sort_by="TIMECREATED", sort_order="DESC",
    ).data
    preferred = [i for i in images if "minimal" not in i.display_name.lower()
                 and "gpu" not in i.display_name.lower()]
    chosen = (preferred or images or [None])[0]
    if chosen is None:
        raise Outcome("config_error", f"No image found for {cfg.os_name} {cfg.os_version} on "
                                      f"{cfg.shape}. Set OCI_IMAGE_OCID or OS_NAME / OS_VERSION.")
    log(f"Using image: {chosen.display_name}")  # public Oracle image name, not secret
    return chosen.id


# Always Free quota names in the OCI Limits service (informational check only).
_QUOTA_NAMES = {
    "VM.Standard.A1.Flex": "standard-a1-core-count",
    "VM.Standard.E2.1.Micro": "vm-standard-e2-1-micro-count",
}


def report_quota(cfg, clients, ad):
    """Log how much of the shape's service limit is still available. Best effort only:
    the launch call's LimitExceeded answer stays the source of truth."""
    limit_name = _QUOTA_NAMES.get(cfg.shape)
    if not (limit_name and clients.limits):
        return
    for kwargs in ({"availability_domain": ad}, {}):
        try:
            data = clients.limits.get_resource_availability(
                "compute", limit_name, cfg.tenancy, **kwargs).data
        except Exception:  # noqa: BLE001 - purely informational
            continue
        log("Service limit check", limit=limit_name, used=data.used, available=data.available,
            scope=short_ad(ad) if kwargs else "region")
        if data.available is not None and data.available <= 0:
            log("Limits API reports no remaining quota for this shape; launches will likely fail "
                "with LimitExceeded (an instance may already use it).", "WARN")
        return
    log("Service limit check unavailable (permissions or limit scope) - continuing.", limit=limit_name)


def public_ip_of(cfg, clients, instance_id):
    atts = clients.compute.list_vnic_attachments(
        compartment_id=cfg.compartment, instance_id=instance_id).data
    for att in atts:
        if att.lifecycle_state == "ATTACHED":
            vnic = clients.network.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                return vnic.public_ip
    return None


def wait_for_state(cfg, clients, instance_id):
    """Poll until RUNNING / TERMINATED, tolerating transient errors. Returns last state."""
    end = _now() + cfg.launch_wait_seconds
    state = "UNKNOWN"
    while _now() < end:
        try:
            state = clients.compute.get_instance(instance_id).data.lifecycle_state
        except Exception as err:  # noqa: BLE001
            if classify(err) not in (RATE_LIMIT, TRANSIENT):
                raise
            log("Polling instance state failed, will retry", "WARN", **error_fields(err))
        else:
            log("Instance state", state=state)
            if state in ("RUNNING", "TERMINATED", "TERMINATING"):
                return state
        _sleep(10)
    return state


def report_instance(cfg, clients, inst_id, state, size_text, how):
    mask(inst_id)
    try:
        ip = public_ip_of(cfg, clients, inst_id)
    except Exception:  # noqa: BLE001 - IP is nice to have
        ip = None
    mask(ip)
    ip_text = ip or "(not assigned yet - check the console)"
    send_email(
        cfg,
        f"OCI instance {how}",
        f"Your Oracle Cloud instance is {state}.\n\n"
        f"Name:      {cfg.display_name}\n"
        f"Shape:     {cfg.shape} ({size_text})\n"
        f"Region:    {cfg.region}\n"
        f"State:     {state}\n"
        f"Public IP: {ip_text}\n"
        f"OCID:      {inst_id}\n\n"
        f"Connect:   ssh -i <your-private-key> ubuntu@{ip_text}\n"
        f"(Oracle Linux images use the user 'opc' instead of 'ubuntu'.)\n\n"
        f"The GitHub workflow will now disable itself.\n",
    )


def size_text(cfg, ocpus, mem):
    return f"{ocpus:g} OCPU/{mem:g} GB" if cfg.is_flex else "fixed size"


def build_launch_details(cfg, ad, subnet_id, image_id, ocpus, mem):
    return oci.core.models.LaunchInstanceDetails(
        compartment_id=cfg.compartment,
        availability_domain=ad,
        display_name=cfg.display_name,
        shape=cfg.shape,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem) if cfg.is_flex else None,
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id, boot_volume_size_in_gbs=cfg.boot_volume_gb),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": cfg.ssh_public_key},
    )


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #


def provision(cfg, clients):
    """Returns a result string (see module docstring) or raises Outcome."""
    verify_auth_and_region(cfg, clients)

    existing = find_existing_instance(cfg, clients)
    if existing:
        log("Instance with this DISPLAY_NAME already exists - nothing to launch.",
            state=existing.lifecycle_state)
        if not cfg.dry_run:
            report_instance(cfg, clients, existing.id, existing.lifecycle_state,
                            "existing instance", "already exists")
        return "exists"

    ads = pick_availability_domains(cfg, clients)
    subnet_id = pick_subnet(cfg, clients)
    image_id = pick_image(cfg, clients)
    report_quota(cfg, clients, ads[0])
    sizes = ", ".join(size_text(cfg, o, m) for o, m in cfg.sizes)
    log("Launch plan", region=cfg.region, shape=cfg.shape, sizes=f"[{sizes}]",
        ads="[" + ",".join(short_ad(a) for a in ads) + "]", boot_gb=cfg.boot_volume_gb,
        run_minutes=f"{cfg.run_minutes:g}", interval=f"{cfg.retry_interval}s")

    if cfg.dry_run:
        log("DRY_RUN=true: all pre-flight checks passed, launch_instance NOT called.")
        return "dry_run_ok"

    deadline = _now() + cfg.run_minutes * 60
    attempt = 0
    consecutive_errors = 0
    # One idempotency token per (AD, size). It is reused only after an *ambiguous* failure
    # (timeout / 5xx), so a request that actually succeeded server-side is never duplicated.
    tokens = {}

    while True:
        attempt += 1
        wait = None
        limit_refusals = 0
        combos = [(ad, o, m) for ad in ads for o, m in cfg.sizes]

        for idx, (ad, ocpus, mem) in enumerate(combos):
            size = size_text(cfg, ocpus, mem)
            key = (ad, ocpus, mem)
            token = tokens.setdefault(key, uuid.uuid4().hex)
            ctx = {"attempt": attempt, "ad": short_ad(ad), "shape": cfg.shape, "size": size}
            try:
                inst = clients.compute.launch_instance(
                    build_launch_details(cfg, ad, subnet_id, image_id, ocpus, mem),
                    opc_retry_token=token,
                    retry_strategy=oci.retry.NoneRetryStrategy(),
                ).data
            except Exception as err:  # noqa: BLE001 - classified below
                kind = classify(err)
                fields_ = {**ctx, **error_fields(err), "category": kind or "unknown"}
                if kind is None:
                    raise
                if kind == CAPACITY:
                    tokens.pop(key, None)
                    consecutive_errors = 0
                    log("Out of capacity", "INFO", **fields_, decision="next")
                    if idx < len(combos) - 1:
                        _sleep(3)  # brief gap between sizes / ADs
                    continue
                if kind == LIMIT:
                    tokens.pop(key, None)
                    consecutive_errors = 0
                    limit_refusals += 1
                    # Quota partly used elsewhere? A smaller size may still fit.
                    log("Service limit exceeded for this size", "WARN", **fields_, decision="next")
                    if limit_refusals == len(combos):
                        raise Outcome(
                            "limit_exceeded",
                            "Every size was refused with a service-limit/quota error "
                            f"({describe_error(err)}). Your Always Free quota for {cfg.shape} is "
                            "probably used by another instance (check Compute > Instances in "
                            "every compartment), or SHAPE_CONFIGS asks for more than the limit.")
                    continue
                if kind in (RATE_LIMIT, TRANSIENT):
                    consecutive_errors += 1
                    if consecutive_errors >= cfg.max_transient_errors:
                        log("Too many consecutive transient errors, ending this run", "WARN",
                            **fields_, decision="stop")
                        return "transient_error"
                    # The launch may have gone through despite the error: check before retrying.
                    try:
                        found = find_existing_instance(cfg, clients)
                    except Exception:  # noqa: BLE001
                        found = None
                    if found:
                        log("Instance appeared after an ambiguous error.", **ctx)
                        return finish_launch(cfg, clients, found.id, size)
                    wait = backoff_delay(consecutive_errors, cfg.retry_interval, cfg.max_backoff)
                    log("Retryable API error", "WARN", **fields_, decision="backoff",
                        next_delay=f"{wait:.0f}s")
                    break
                if kind == AUTH:
                    raise Outcome("auth_error", f"Launch refused: {describe_error(err)}. Check the "
                                                "IAM policy lets this user manage instances in the "
                                                "compartment, and the compartment/subnet/image OCIDs.")
                raise Outcome("config_error", f"Launch request rejected: {describe_error(err)}")

            consecutive_errors = 0
            tokens.pop(key, None)
            log("Launch accepted! Waiting for RUNNING...", **ctx)
            result = finish_launch(cfg, clients, inst.id, size)
            if result:
                return result
            # Instance was terminated right away (capacity reclaimed): keep going.

        cycle_result = "no_capacity" if wait is None else "transient_error"
        if wait is None:
            wait = jittered(cfg.retry_interval)
        remaining = deadline - _now()
        if remaining < wait:
            log("Run window used up; the next scheduled run will retry.", attempts=attempt,
                result=cycle_result)
            return cycle_result
        log("Waiting before next attempt", attempt=attempt, next_delay=f"{wait:.0f}s",
            remaining=f"{remaining / 60:.1f}min")
        _sleep(wait)


def finish_launch(cfg, clients, instance_id, size):
    """Wait for the instance. Returns 'created', or None if it got terminated."""
    mask(instance_id)
    state = wait_for_state(cfg, clients, instance_id)
    if state in ("TERMINATED", "TERMINATING"):
        log(f"Instance went to {state} right after launch (capacity reclaimed). Retrying.", "WARN")
        return None
    if state == "RUNNING":
        log("SUCCESS: instance is RUNNING. Details sent by email (not logged).", size=size)
    else:
        log("Instance launched but not RUNNING yet; it exists, so no more attempts will be made.",
            "WARN", state=state, size=size)
    report_instance(cfg, clients, instance_id, state, size, "created")
    return "created"


DONE_RESULTS = {"created", "exists"}
EXIT_CODES = {"limit_exceeded": EXIT_CONFIG, "auth_error": EXIT_CONFIG, "config_error": EXIT_CONFIG}


def main(environ=None):
    started = _now()
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    log("OCI sniper starting", run_id=run_id,
        run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT"), event=os.environ.get("GITHUB_EVENT_NAME"))
    cfg = None
    message = ""
    # Never let a raw traceback reach the log: OCI errors embed OCIDs and URLs.
    try:
        cfg = load_config(environ)
        if cfg.dry_run:
            log("DRY RUN mode: nothing will be created.")
        result = provision(cfg, make_clients(cfg))
    except ConfigError as err:
        result, message = "config_error", str(err)
    except Outcome as out:
        result, message = out.result, out.message
    except Exception as err:  # noqa: BLE001
        kind = classify(err)
        if kind in (RATE_LIMIT, TRANSIENT):
            result, message = "transient_error", f"{type(err).__name__}: {redact(err)}"
            if isinstance(err, oci.exceptions.ServiceError):
                message = describe_error(err)
        elif kind == AUTH and isinstance(err, oci.exceptions.ServiceError):
            result, message = "auth_error", (describe_error(err) + " (check OCI_USER_OCID / "
                                             "OCI_TENANCY_OCID / OCI_FINGERPRINT / OCI_PRIVATE_KEY "
                                             "and IAM policies)")
        elif isinstance(err, oci.exceptions.ServiceError):
            result, message = "config_error", describe_error(err)
        else:
            result, message = "config_error", f"Unexpected {type(err).__name__}: {redact(err)}"

    done = result in DONE_RESULTS and not (cfg and cfg.dry_run)
    set_github_output("result", result)
    set_github_output("done", "true" if done else "false")
    elapsed = _now() - started
    level = "ERROR" if result in EXIT_CODES else ("WARN" if result == "transient_error" else "INFO")
    if message:
        log(message, level)
    log("Run finished", level, result=result, done=str(done).lower(), elapsed=f"{elapsed:.0f}s")
    if result in EXIT_CODES:
        annotate("error", f"{result}: {message}")
    elif result == "transient_error":
        annotate("warning", f"transient_error: {message or 'OCI API kept failing; next run retries'}")
    write_step_summary([
        "### OCI sniper",
        "",
        "| field | value |", "|---|---|",
        f"| result | `{result}` |",
        f"| region | `{cfg.region if cfg else 'n/a'}` |",
        f"| shape | `{cfg.shape if cfg else 'n/a'}` |",
        f"| dry run | `{bool(cfg and cfg.dry_run)}` |",
        f"| elapsed | {elapsed:.0f}s |",
        *( [f"| detail | {message} |"] if message else [] ),
    ])
    return EXIT_CODES.get(result, EXIT_OK)


if __name__ == "__main__":
    sys.exit(main())
