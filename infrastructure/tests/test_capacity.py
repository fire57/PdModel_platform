import json
import os
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

import pytest
import yaml

INFRA = Path(__file__).resolve().parents[1]
GPU = "nvidia.com/gpu"


@pytest.fixture(scope="module", params=["staging", "production"])
def plans(request, tmp_path_factory):
    source = INFRA / "environments" / request.param
    root = tmp_path_factory.mktemp(request.param)
    target = root / "environments" / request.param
    target.mkdir(parents=True)
    for path in (*source.glob("*.tf"), *INFRA.glob("modules/*/*.tf")):
        dest = root / path.relative_to(INFRA)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
    shutil.copy(source / ".terraform.lock.hcl", target)
    shutil.copy(INFRA / "tests/scaling.tftest.hcl", target)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TF_")}
    env["CHECKPOINT_DISABLE"] = "1"
    subprocess.run(
        [
            "terraform",
            "init",
            "-backend=false",
            "-input=false",
            "-lockfile=readonly",
            f"-plugin-dir={source / '.terraform/providers'}",
        ],
        cwd=target,
        env=env,
        check=True,
    )
    result = subprocess.run(
        ["terraform", "test", "-json", "-verbose"],
        cwd=target,
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert result.returncode == 0, [
        e["diagnostic"] for e in events if "diagnostic" in e
    ]
    return {
        event["@testrun"]: event["test_plan"]["resource_changes"]
        for event in events
        if event["type"] == "test_plan"
    }


@pytest.mark.parametrize("device", ["cpu", "cuda"])
def test_cluster_service_accounts(plans, device):
    changes = plans[device]
    resources = {item["address"]: item["change"]["after"] for item in changes}
    cluster = resources["module.kubernetes.yandex_kubernetes_cluster.main"]
    master = resources["module.kubernetes.yandex_iam_service_account.master"]["id"]
    nodes = resources["module.kubernetes.yandex_iam_service_account.nodes"]["id"]
    assert master and nodes and master != nodes
    assert cluster["service_account_id"] == master
    assert cluster["node_service_account_id"] == nodes
    roles = defaultdict(set)
    for item in changes:
        if item["type"] == "yandex_resourcemanager_folder_iam_member":
            grant = item["change"]["after"]
            roles[grant["member"]].add(grant["role"])
    assert "k8s.clusters.agent" in roles[f"serviceAccount:{master}"]
    assert not roles[f"serviceAccount:{nodes}"]


@pytest.mark.parametrize("device", ["cpu", "cuda"])
def test_api_capacity(plans, device):
    values = "modelRelease=test,releaseStore=/store,dvcRemote=/dvc"
    if device == "cuda":
        values += ",device=cuda"
    rendered = subprocess.check_output(
        [
            "helm",
            "template",
            "scoring",
            str(INFRA.parent / "deploy/chart"),
            "--set-string",
            values,
        ],
        text=True,
    )
    manifests = {
        (doc["kind"], doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(rendered)
        if doc
    }
    config = manifests["ConfigMap", "scoring-config"]["data"]
    assert config["SCORING_DEVICE"] == device
    hpa = manifests["HorizontalPodAutoscaler", "api"]["spec"]
    deployment = manifests["Deployment", "api"]["spec"]
    rollout = deployment["strategy"]["rollingUpdate"]
    pod = deployment["template"]["spec"]
    resources = pod["containers"][0]["resources"]
    assert (hpa["minReplicas"], hpa["maxReplicas"]) == (2, 6)
    assert rollout == {"maxUnavailable": 0, "maxSurge": 1}
    groups = [
        item["change"]["after"]
        for item in plans[device]
        if item["type"] == "yandex_kubernetes_node_group"
    ]
    assert sum(g["node_labels"]["workload"] == "cpu" for g in groups) == 3
    gpu = [g for g in groups if g["node_labels"]["workload"] == "gpu"]
    if device == "cpu":
        assert not gpu
        assert pod.get("nodeSelector", {}).get("workload") != "gpu"
        assert GPU not in resources["requests"] and GPU not in resources["limits"]
        return

    (group,) = gpu
    assert group["node_labels"] == pod["nodeSelector"]
    assert f"{GPU}=present:NoSchedule" in group["node_taints"]
    toleration = {"key": GPU, "operator": "Exists", "effect": "NoSchedule"}
    assert toleration in pod["tolerations"]
    assert group["instance_template"][0]["resources"][0]["gpus"] == 1
    assert resources["requests"][GPU] == resources["limits"][GPU] == 1
    scale = group["scale_policy"][0]["auto_scale"][0]
    assert scale["min"] == scale["initial"] == hpa["minReplicas"]
    assert scale["max"] == hpa["maxReplicas"] + rollout["maxSurge"]
