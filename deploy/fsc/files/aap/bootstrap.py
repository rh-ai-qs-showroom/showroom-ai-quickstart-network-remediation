"""Enable the catalog assistant and issue one organization-scoped controller token."""
import os
import secrets
import ssl
from base64 import b64decode
from pathlib import Path

from api import API, StatusError, wait_for

GATEWAY = "/api/gateway/v1/"
SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
MERGE = "application/merge-patch+json"


def field(secret, key):
    return b64decode(secret.get("data", {}).get(key, "")).decode()


def find(api, resource, **filters):
    rows = api.listing(resource, prefix=GATEWAY, **filters)
    if len(rows) > 1:
        raise RuntimeError(f"Ambiguous gateway {resource}")
    return rows[0] if rows else None


def seat_identity(admin, url, seat, password):
    marker = "adnr-seat:" + seat
    org = find(admin, "organizations", name=seat)
    if not org:
        org = admin.request("POST", GATEWAY + "organizations/", {"name": seat, "description": marker})
    if org["description"] != marker:
        raise RuntimeError("AAP organization already exists with a different owner")
    user = find(admin, "users", username=seat)
    if not user:
        user = admin.request("POST", GATEWAY + "users/", {
            "username": seat, "password": password, "email": f"{seat}@example.invalid",
        })
    # Authenticate before granting any role to an existing account.
    identity = API(url, basic=f"{seat}:{password}")
    me, = identity.request("GET", GATEWAY + "me/")["results"]
    if me["id"] != user["id"] or me["is_superuser"] or me.get("is_platform_auditor"):
        raise RuntimeError("Expected a dedicated, non-administrator platform identity")
    role = find(admin, "role_definitions", name="Organization Admin")
    grant = {"role_definition": role["id"], "user": user["id"], "object_id": org["id"]}
    if not find(admin, "role_user_assignments", **grant):
        admin.request("POST", GATEWAY + "role_user_assignments/", grant)
    return identity


def verify_token(url, token, seat):
    api = API(url, token)
    me, = api.request("GET", "/api/controller/v2/me/")["results"]
    orgs = api.listing("organizations")
    if (me["username"] != seat or me["is_superuser"] or me["is_system_auditor"] or
            [org["name"] for org in orgs] != [seat]):
        raise ValueError("Controller token must have access to exactly the assigned organization")
    return True


def main():
    seat = os.environ["SEAT"]
    kube = API("https://kubernetes.default.svc", (SA / "token").read_text().strip(),
               ssl.create_default_context(cafile=str(SA / "ca.crt")))
    aap = "/api/v1/namespaces/aap/secrets/"
    if os.environ["ENABLE_ASSISTANT"] == "true":
        kube.request("PATCH", "/apis/aap.ansible.com/v1alpha1/namespaces/aap/ansibleautomationplatforms/aap",
                     {"spec": {"lightspeed": {"disabled": False, "chatbot_config_secret_name": os.environ["MODEL_SECRET"]}}}, MERGE)
    url = Path("/admin/url").read_text().strip().rstrip("/")
    if not url.startswith("https://") or url != os.environ["AAP_URL"].rstrip("/"):
        raise ValueError("Catalog gateway URL differs from the CNV administrator Secret")
    admin = API(url, basic=Path("/admin/username").read_text() + ":" + Path("/admin/password").read_text())
    private = aap + seat + "-identity"
    state = kube.request("GET", private)
    password = field(state, "password")
    if not password:
        password = secrets.token_urlsafe(32)
        kube.request("PATCH", private, {"metadata": {"resourceVersion": state["metadata"]["resourceVersion"]},
                                        "stringData": {"password": password}}, MERGE)
    identity = seat_identity(admin, url, seat, password)
    token = field(state, "token")
    if token:
        try:
            verify_token(url, token, seat)
        except StatusError as exc:
            if exc.status != 401:
                raise
            token = ""
    if not token:
        token = identity.request("POST", GATEWAY + "tokens/", {
            "scope": "write", "description": "Network Remediation FSC", "application": None,
        })["token"]
        kube.request("PATCH", private, {"stringData": {"token": token}}, MERGE)
    wait_for(lambda: verify_token(url, token, seat), "controller identity replication")
    key = wait_for(lambda: field(kube.request("GET", aap + "aap-lightspeed-chatbot-api-key"), "api_key"),
                   "operator-generated Lightspeed API key", timeout=1500)
    kube.request("PATCH", f"/api/v1/namespaces/{seat}/secrets/adnr-aap-access",
                 {"stringData": {"AAP_TOKEN": token, "api_key": key}}, MERGE)
    print(f"Controller and Ansible Lightspeed credentials ready for {seat}", flush=True)


if __name__ == "__main__":
    main()
