"""Enable the pilot's two components on the FSC-provisioned OpenShift AI 3 DSC."""
import json
import ssl
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DSC = "/apis/datasciencecluster.opendatahub.io/v2/datascienceclusters/default-dsc"
COMPONENTS = {"kserve": "KserveReady", "llamastackoperator": "LlamaStackOperatorReady"}
APIS = {
    "/apis/serving.kserve.io/v1beta1": "inferenceservices",
    "/apis/llamastack.io/v1alpha1": "llamastackdistributions",
}
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def request(path, patch=None):
    headers = {"Authorization": "Bearer " + (SERVICE_ACCOUNT / "token").read_text().strip()}
    data = None
    if patch is not None:
        headers["Content-Type"] = "application/merge-patch+json"
        data = json.dumps(patch).encode()
    req = Request("https://kubernetes.default.svc" + path, data=data, headers=headers,
                  method="PATCH" if patch is not None else "GET")
    context = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
    with urlopen(req, context=context, timeout=10) as response:
        return json.load(response)


def reconcile():
    dsc = request(DSC)
    current = dsc["spec"].get("components", {})
    changes = {name: {"managementState": "Managed"} for name in COMPONENTS
               if current.get(name, {}).get("managementState") != "Managed"}
    if changes:
        dsc = request(DSC, {"spec": {"components": changes}})
        # A release that prunes these fields cannot reconcile the requested components.
        for name in changes:
            if dsc["spec"]["components"].get(name, {}).get("managementState") != "Managed":
                raise RuntimeError(f"default-dsc did not accept spec.components.{name}.managementState")
    status = dsc.get("status", {})
    observed = status.get("observedGeneration")
    if observed is not None and observed != dsc["metadata"]["generation"]:
        return "default-dsc is reconciling the updated configuration"
    conditions = {c["type"]: c for c in status.get("conditions", [])}
    pending = []
    for condition in COMPONENTS.values():
        result = conditions.get(condition, {})
        if result.get("status") != "True":
            pending.append(f"{condition}: {result.get('message') or result.get('reason') or 'pending'}")
    if not pending:
        for path, resource in APIS.items():
            if not any(r["name"] == resource for r in request(path)["resources"]):
                pending.append(f"{path} does not serve {resource} yet")
    return ", ".join(pending)


def main():
    deadline = time.monotonic() + 19 * 60
    previous = None
    while time.monotonic() < deadline:
        try:
            pending = reconcile()
        except HTTPError as error:
            message = f"{error.code} for {error.url}: {error.read().decode(errors='replace')}"
            if error.code not in (404, 409, 429, 500, 502, 503, 504):
                raise SystemExit(message) from error
            pending = message
        except (URLError, TimeoutError) as error:
            pending = str(error)
        if not pending:
            print("KServe and Llama Stack are ready and both workload APIs are served.")
            return
        if pending != previous:
            print(f"Waiting for OpenShift AI: {pending}", flush=True)
            previous = pending
        time.sleep(5)
    raise SystemExit(f"Timed out waiting for OpenShift AI: {previous}")


if __name__ == "__main__":
    main()
