# /// script
# dependencies = ["PyYAML==6.0.3"]
# ///
"""Render the FSC parent and its actual child charts without a cluster."""
from base64 import b64decode
import os
import subprocess
import tempfile
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parent / "fsc"
NAMESPACE = "openshift-gitops"


def run(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True)


def render(name, chart, namespace, values):
    text = run("helm", "template", name, chart, "-n", namespace, "-f", values)
    return [doc for doc in yaml.safe_load_all(text) if doc]


def write_values(path, values):
    path.write_text(yaml.safe_dump(values))
    return path


def checkout(source, path):
    run("git", "init", "--quiet", path)
    run("git", "fetch", "--quiet", "--depth=1", source["repoURL"], source["targetRevision"], cwd=path)
    run("git", "checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=path)
    return run("git", "rev-parse", "HEAD", cwd=path).strip()


def check_seat_access(objects, hub, resources):
    edge = hub + "-edge"
    policies = {(o["metadata"]["namespace"], o["metadata"]["name"]): o["spec"]
                for o in objects if o["kind"] == "NetworkPolicy"}
    for ns in (hub, edge):
        default = policies[ns, "isolate-seat"]
        assert default["podSelector"] == {} and default["ingress"] == []
    assert policies[hub, "hub-internal"]["ingress"] == [{"from": [{"podSelector": {}}]}]
    routes = policies[hub, "dashboard-routes"]
    assert routes["ingress"] == [{
        "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "openshift-ingress"}}}],
        "ports": [{"protocol": "TCP", "port": 8888}],
    }]
    selector = routes["podSelector"]["matchExpressions"][0]
    for name in ("hub-frontend", "hub-ran-frontend"):
        pod = resources["Deployment", hub, name]["spec"]["template"]
        assert pod["metadata"]["labels"][selector["key"]] in selector["values"]
        assert resources["Service", hub, name]["spec"]["ports"][0]["targetPort"] == 8888
    role = next(o for o in objects if o["kind"] == "Role" and
                o["metadata"]["namespace"] == edge and o["metadata"]["name"] == "adnr-network-mcp")
    assert any(rule.get("resourceNames") == ["edge-nginx"] and {"patch", "watch"} <= set(rule["verbs"])
               for rule in role["rules"] if "deployments" in rule["resources"])


def check_seat(objects, namespace, secret_name, temp, charts, real=False):
    project = next(o["spec"] for o in objects if o["kind"] == "AppProject" and o["metadata"]["name"] == namespace)
    destinations = {d["namespace"] for d in project["destinations"]}
    assert destinations == {namespace, namespace + "-edge"}
    apps = [o for o in objects if o["kind"] == "Application" and o["spec"]["project"] == namespace]
    assert {a["spec"]["source"]["helm"]["releaseName"] for a in apps} == ({"edge", "hub", "mcp", "cpu"} if real else {"edge", "hub", "mcp"})
    resources = {}
    for app in apps:
        spec = app["spec"]
        source = spec["source"]
        dest = spec["destination"]["namespace"]
        assert dest in destinations and source["repoURL"] in project["sourceRepos"]
        name = source["helm"]["releaseName"]
        assert "offline-test-only" not in source["helm"]["values"]
        values = temp / f"{namespace}-{name}.yaml"
        values.write_text(source["helm"]["values"])
        for obj in render(name, charts[name], dest, values):
            ns = obj["metadata"].get("namespace", dest)
            key = (obj["kind"], ns, obj["metadata"]["name"])
            assert ns == dest and key not in resources, key
            assert obj["kind"] not in {"Namespace", "ClusterRole", "ClusterRoleBinding"}, key
            resources[key] = obj

    for mcp in ["openshift", "kafka", "aap", "servicenow"]:
        for kind in ["Service", "Deployment"]:
            assert (kind, namespace, "mcp-noc-" + mcp) in resources
    agent = resources["Deployment", namespace, "hub-agent-service"]
    agent_env = agent["spec"]["template"]["spec"]["containers"][0]["env"]
    tools = next(e["value"] for e in agent_env if e["name"] == "ENABLED_MCP_SERVERS")
    assert set(tools.split(",")) == {"noc-openshift", "noc-kafka", "noc-aap", "noc-servicenow"}
    ran = resources["Deployment", namespace, "hub-ran-remediation-service"]
    assert ran["spec"]["template"]["spec"]["containers"][0]["image"] == (
        "quay.io/rh-ai-quickstart/hub-ran-remediation-service:0.1.5"
    )
    def env(name):
        container = resources["Deployment", namespace, name]["spec"]["template"]["spec"]["containers"][0]
        return {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}

    runtime = "adnr-aap-access" if real else "noc-aap-secret"
    aap_url = "https://aap.example.invalid" if real else "http://aap-mock:8080"
    for deployment in ("hub-ran-remediation-service", "mcp-noc-aap"):
        assert env(deployment)["AAP_URL"] == aap_url
        assert env(deployment)["AAP_TOKEN"] == {"secretKeyRef": {
            "name": runtime, "key": "AAP_TOKEN", **({"optional": True} if deployment.startswith("hub-") else {})}}
    assert (("Deployment", namespace, "aap-mock") in resources) != real
    assert (("StatefulSet", namespace, "gitea") in resources) == real
    assert (("Secret", namespace, "noc-aap-secret") in resources) != real
    for deployment, key in (("hub-agent-service", "GRANITE_MODEL_NAME"), ("hub-chatbot-service", "MODEL_NAME"),
                            ("hub-ran-chatbot-service", "MODEL_NAME"), ("hub-ran-rca-service", "GRANITE_MODEL_NAME")):
        assert env(deployment)[key] == "adnr-llm/llama-scout-17b", (deployment, key)
    if real:
        assert env("hub-agent-service")["LIGHTSPEED_URL"] == "https://adnr-lightspeed-demo.apps.example.invalid"
        assert env("hub-agent-service")["LIGHTSPEED_VERIFY_SSL"] == "true"
        assert env("hub-agent-service")["LIGHTSPEED_TOKEN"]["secretKeyRef"] == {"name": runtime, "key": "api_key"}
        assert env("mcp-noc-aap")["GITEA_URL"] == "http://gitea:3000"
        mcp = resources["Deployment", namespace, "mcp-noc-aap"]["spec"]["template"]["spec"]
        assert any(v.get("secret", {}).get("secretName") == "noc-gitea-secret" for v in mcp["volumes"])
        assert ("Deployment", namespace + "-edge", "microservice-b") in resources
    else:
        assert env("hub-agent-service")["LIGHTSPEED_URL"] == ""
    assert ("Deployment", namespace + "-edge", "edge-nginx") in resources
    kafka = resources["StatefulSet", namespace, "kafka"]["spec"]
    assert kafka["volumeClaimTemplates"][0]["spec"].get("storageClassName") is None
    distribution = next(o for (k, _, _), o in resources.items() if k == "LlamaStackDistribution")
    assert {"secretKeyRef": {"name": secret_name, "key": "api-key"}} in [
        env.get("valueFrom") for env in distribution["spec"]["server"]["containerSpec"]["env"]
    ]
    predictors = [o for o in objects if o["kind"] == "InferenceService" and o["metadata"]["namespace"] == namespace]
    tasks = set()
    for obj in predictors:
        container = obj["spec"]["predictor"]["containers"][0]
        assert container["image"] == "quay.io/rh-ai-quickstart/noc-ran-ml-service:0.1.5"
        env = {e["name"]: e["value"] for e in container["env"]}
        tasks.add(env["TASK"])
        assert len(env["STORAGE_URI"].split(":")[-1]) == 40
    assert tasks == {"detect", "classify"}
    check_seat_access(objects, namespace, resources)
    return len(resources)


def check_ai_bootstrap(objects):
    def wave(obj):
        return int(obj["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave", 0))

    jobs = [o for o in objects if o["kind"] == "Job" and o["metadata"]["name"].endswith("-enable-ai")]
    assert len(jobs) == 1
    job = jobs[0]
    assert job["metadata"]["annotations"]["argocd.argoproj.io/hook"] == "Sync"
    name = job["metadata"]["name"]
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == name
    assert job["metadata"]["namespace"] == NAMESPACE
    assert pod["containers"][0]["args"][0].strip() == (CHART / "files/enable-ai.py").read_text().strip()
    auth = {o["kind"]: o for o in objects if o["metadata"]["name"] == name and o["kind"] != "Job"}
    assert set(auth) == {"ServiceAccount", "ClusterRole", "ClusterRoleBinding"}
    assert all(wave(o) < wave(job) for o in auth.values())
    assert auth["ClusterRoleBinding"]["subjects"] == [{"kind": "ServiceAccount", "namespace": NAMESPACE, "name": name}]
    assert auth["ClusterRoleBinding"]["roleRef"]["name"] == name
    assert auth["ClusterRole"]["rules"][0] == {
        "apiGroups": ["datasciencecluster.opendatahub.io"], "resources": ["datascienceclusters"],
        "resourceNames": ["default-dsc"], "verbs": ["get", "patch"],
    }
    assert all(o["kind"] != "DataScienceCluster" for o in objects)
    for obj in objects:
        if obj["kind"] in ("Application", "InferenceService"):
            assert wave(obj) > wave(job)
        if obj["kind"] == "InferenceService":
            assert obj["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == "SkipDryRunOnMissingResource=true"


def main(temp):
    # Build the same clean hub tree Argo gets. Never borrow local subcharts.
    for key in ["CACHE", "CONFIG", "DATA"]:
        os.environ[f"HELM_{key}_HOME"] = str(temp / key.lower())
    fixture = yaml.safe_load((CHART / "pilot.example.yaml").read_text())
    one = render("field-content", CHART, NAMESPACE, CHART / "pilot.example.yaml")
    check_ai_bootstrap(one)
    sources = {o["spec"]["source"]["helm"]["releaseName"]: o["spec"]["source"]
               for o in one if o["kind"] == "Application"}
    assert sources["edge"]["repoURL"] == sources["hub"]["repoURL"]
    assert sources["edge"]["targetRevision"] == sources["hub"]["targetRevision"]
    repo = temp / "quickstart"
    sha = checkout(sources["hub"], repo)
    charts = {name: repo / sources[name]["path"] for name in ["hub", "edge"]}
    mcp = sources["mcp"]
    run("helm", "repo", "add", "ai-architecture-charts", mcp["repoURL"])
    run("helm", "dependency", "build", charts["hub"])
    run("helm", "pull", mcp["chart"], "--repo", mcp["repoURL"], "--version", mcp["targetRevision"],
        "--untar", "--untardir", temp)
    charts["mcp"] = temp / mcp["chart"]
    check_seat(one, "adnr-demo-user1", "adnr-maas", temp, charts)
    owned = [o for o in one if o["kind"] == "Secret"]
    assert [(o["metadata"]["name"], o["metadata"]["namespace"]) for o in owned] == [("adnr-maas", "adnr-demo-user1")]

    fixture["user"]["count"] = 2
    fixture["multi_user"]["users"].append({"username": "user2"})
    values = write_values(temp / "order.yaml", fixture)
    rejected = subprocess.run(["helm", "template", "field-content", CHART, "-f", values], capture_output=True, text=True)
    assert rejected.returncode and "existingMaaSSecret" in rejected.stderr
    fixture["existingMaaSSecret"] = "seat-maas"
    two = render("field-content", CHART, NAMESPACE, write_values(values, fixture))
    check_ai_bootstrap(two)
    assert all(o["kind"] != "Secret" for o in two)
    for n in (1, 2):
        ns = f"adnr-demo-user{n}"
        count = check_seat(two, ns, "seat-maas", temp, charts)
        print(f"{ns}: {count} child resources")
    fixture.update(aap={"url": "https://aap.example.invalid", "adminPassword": "admin-canary"},
                   deployer={"domain": "apps.example.invalid"})
    fixture["bases"]["aap"] = True
    charts["cpu"] = repo / "e2e-showcase/cpu-misconfiguration/chart"
    for seats in (2, 1):
        fixture["existingMaaSSecret"] = "seat-maas" if seats == 2 else ""
        fixture["user"]["count"] = seats
        fixture["multi_user"]["users"] = fixture["multi_user"]["users"][:seats]
        real = render("field-content", CHART, NAMESPACE, write_values(values, fixture))
        assert "admin-canary" not in yaml.safe_dump(real)
        model, = [o for o in real if o["kind"] == "Secret" and "chatbot_model" in o.get("data", {})]
        assert model["metadata"]["namespace"] == "aap"
        assert {k: b64decode(v).decode() for k, v in model["data"].items()} == {
            "chatbot_model": "llama-scout-17b", "chatbot_token": fixture["litemaas"]["apiKey"],
            "chatbot_url": fixture["litemaas"]["apiUrl"], "chatbot_llm_provider_type": "rhoai_vllm"}
        check_ai_bootstrap(real)
        for seat in fixture["multi_user"]["users"]:
            ns = f"adnr-demo-{seat['username']}"
            parent = {(o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]): o for o in real}
            viewer = parent["Role", ns, "aap-console-viewer"]
            assert viewer["rules"] == [{"apiGroups": [""], "resources": ["secrets"],
                                        "resourceNames": ["adnr-aap-console"], "verbs": ["get"]}]
            assert parent["RoleBinding", ns, "aap-console-viewer"]["subjects"][0]["name"] == seat["username"]
            assert parent["Job", "aap", ns + "-bootstrap"]["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "0"
            job = parent["Job", ns, ns + "-provision"]
            assert job["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "2"
            assert job["spec"]["template"]["spec"]["automountServiceAccountToken"] is False
            assert "aap-admin-credentials" not in yaml.safe_dump([o for o in real if o["metadata"].get("namespace") == ns])
            count = check_seat(real, ns, fixture["existingMaaSSecret"] or "adnr-maas", temp, charts, real=True)
            print(f"{ns}: real AAP, {count} child resources")
    fixture["litemaas"]["model"] = "wrong-model"
    rejected = subprocess.run(["helm", "template", "field-content", CHART, "-f", write_values(values, fixture)],
                              text=True, capture_output=True)
    assert rejected.returncode and "llama-scout-17b" in rejected.stderr
    print(f"Single-seat and two-seat renders passed against upstream {sha}.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="adnr-fsc-") as folder:
        main(Path(folder))
