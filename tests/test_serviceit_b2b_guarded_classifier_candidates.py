"""Offline checks for distinct, attested B2B candidate image assembly."""
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"
spec = importlib.util.spec_from_file_location("guarded_classifier", MODULE)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def assembly(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    data = b"# exact reviewed classifier\n"
    (stage / cutover.CLASSIFIER).write_bytes(data)
    new_sha = hashlib.sha256(data).hexdigest()
    old_sha = "a" * 64
    expected = {}
    images, live, commands = {}, {}, []
    for i, name in enumerate(cutover.CLASSIFIER_ROLES, 1):
        cid, iid = str(i) * 64, "sha256:" + str(i+2) * 64
        expected[name] = (cid, iid)
        live[name] = {"Id": cid, "Image": iid, "State": {"Running": True}}
        images[iid] = (iid, ["sha256:" + str(i+4) * 64], old_sha)

    def fake_run(argv, **kwargs):
        commands.append(list(argv))
        assert argv[0] == "docker"
        operation = argv[1]
        if operation == "inspect":
            return SimpleNamespace(returncode=0, stdout=json.dumps([live[argv[-1]]]))
        if operation == "image":
            ref = argv[-1]
            if ref not in images:
                assert not kwargs.get("check", True)
                return SimpleNamespace(returncode=1, stdout="")
            iid, layers, _ = images[ref]
            if "{{json .Config}}" in argv:
                result = json.dumps({"User": "10001:10001", "Env": ["SAFE_DEFAULT=1"],
                                     "Entrypoint": ["python"], "OnBuild": None})
            else:
                result = json.dumps(layers) if "{{json .RootFS.Layers}}" in argv else iid
            return SimpleNamespace(returncode=0, stdout=result)
        if operation == "exec":
            return SimpleNamespace(returncode=0, stdout=old_sha)
        if operation == "run":
            assert "--network" in argv and argv[argv.index("--network")+1] == "none"
            assert "--pull" in argv and argv[argv.index("--pull")+1] == "never"
            assert "--volumes-from" not in argv and "--env" not in argv
            return SimpleNamespace(returncode=0, stdout=images[argv[-4]][2])
        if operation == "tag":
            images[argv[-1]] = images[argv[-2]]
            return SimpleNamespace(returncode=0, stdout="")
        if operation == "build":
            assert "--pull=false" in argv
            assert argv[argv.index("--network")+1] == "none"
            target = argv[argv.index("--tag")+1]
            base = Path(argv[argv.index("-f")+1]).read_text().splitlines()[0].split()[1]
            _, layers, _ = images[base]
            iid = "sha256:" + ("8" if "receiver" in target else "9") * 64
            images[target] = images[iid] = (iid, layers + ["sha256:" + "f"*64], new_sha)
            return SimpleNamespace(returncode=0, stdout="")
        raise AssertionError(operation)

    monkeypatch.setattr(cutover, "run", fake_run)
    return stage, expected, old_sha, new_sha, images, live, commands


def test_candidates_inherit_each_distinct_baseline(assembly):
    stage, expected, old, new, images, live, commands = assembly
    result = cutover.prepare_classifier_candidates(stage, "1234567", expected, old, new)
    assert set(result) == set(expected)
    assert len(set(result.values())) == 2
    for name, candidate in result.items():
        _, base = expected[name]
        assert images[candidate][1][:-1] == images[base][1]
        assert images[candidate][2] == new
        assert live[name]["Image"] == base
    assert {cmd[-2] for cmd in commands if cmd[1] == "tag"} == {v[1] for v in expected.values()}
    assert len([cmd for cmd in commands if cmd[1] == "build"]) == 2
    assert not any(cmd[1] in {"start", "stop", "rename", "rm"} for cmd in commands)


@pytest.mark.parametrize("drift", ["container", "image", "image_bytes", "staged_bytes"])
def test_candidate_preflight_refuses_any_build_on_drift(assembly, drift):
    stage, expected, old, new, images, live, commands = assembly
    name = cutover.WRITER
    if drift == "container":
        live[name]["Id"] = "0"*64
    elif drift == "image":
        live[name]["Image"] = "sha256:" + "0"*64
    elif drift == "image_bytes":
        iid = expected[name][1]
        _, layers, _ = images[iid]
        images[iid] = (iid, layers, "b"*64)
    else:
        (stage / cutover.CLASSIFIER).write_bytes(b"unexpected")
    with pytest.raises(cutover.Blocked):
        cutover.prepare_classifier_candidates(stage, "1234567", expected, old, new)
    assert not any(cmd[1] in {"tag", "build", "start", "stop", "rename", "rm"} for cmd in commands)


def test_wrong_candidate_parent_cannot_pass(assembly, monkeypatch):
    stage, expected, old, new, images, _, _ = assembly
    original_run = cutover.run

    def altered_run(argv, **kwargs):
        result = original_run(argv, **kwargs)
        if argv[1] == "build":
            tag = argv[argv.index("--tag")+1]
            iid, layers, digest = images[tag]
            images[iid] = (iid, ["sha256:" + "0"*64, layers[-1]], digest)
        return result

    monkeypatch.setattr(cutover, "run", altered_run)
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CANDIDATE_PARENT_DRIFT"):
        cutover.prepare_classifier_candidates(stage, "1234567", expected, old, new)


@pytest.mark.parametrize("changed", ["Env", "Entrypoint", "Healthcheck"])
def test_candidate_image_runtime_config_drift_blocks_release(assembly, monkeypatch, changed):
    stage, expected, old, new, _, _, commands = assembly
    original_run = cutover.run

    def altered_run(argv, **kwargs):
        result = original_run(argv, **kwargs)
        if "{{json .Config}}" in argv and argv[-1] in {"sha256:" + "8"*64, "sha256:" + "9"*64}:
            config = json.loads(result.stdout)
            config[changed] = ["unexpected"]
            result.stdout = json.dumps(config)
        return result

    monkeypatch.setattr(cutover, "run", altered_run)
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CANDIDATE_CONFIG_DRIFT"):
        cutover.prepare_classifier_candidates(stage, "1234567", expected, old, new)
    assert not any(cmd[1] in {"start", "stop", "rename", "rm"} for cmd in commands)


@pytest.mark.parametrize("bad_config,code", [
    ('{"OnBuild":["RUN false"]}', "CLASSIFIER_IMAGE_ONBUILD_UNSAFE"),
    ('not-json', "CLASSIFIER_IMAGE_CONFIG_UNVERIFIED"),
    ('{}', "CLASSIFIER_IMAGE_CONFIG_UNVERIFIED"),
])
def test_bad_baseline_config_prevents_all_builds(assembly, monkeypatch, bad_config, code):
    stage, expected, old, new, _, _, commands = assembly
    original_run = cutover.run

    def altered_run(argv, **kwargs):
        result = original_run(argv, **kwargs)
        if "{{json .Config}}" in argv and argv[-1] == expected[cutover.WRITER][1]:
            result.stdout = bad_config
        return result

    monkeypatch.setattr(cutover, "run", altered_run)
    with pytest.raises(cutover.Blocked, match=code):
        cutover.prepare_classifier_candidates(stage, "1234567", expected, old, new)
    assert not any(cmd[1] in {"tag", "build", "start", "stop", "rename", "rm"} for cmd in commands)
