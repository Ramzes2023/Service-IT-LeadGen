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
            suffix = "8" if "receiver" in target else ("7" if "coordinator" in target else "9")
            iid = "sha256:" + suffix * 64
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


@pytest.mark.parametrize("drift", [None, "id", "image", "mount", "alias", "after"])
def test_candidate_probe_pins_readonly_source(monkeypatch, drift):
    old_id = "1" * 64
    old_image = "sha256:" + "2" * 64
    new_image = "sha256:" + "3" * 64
    doc = {"Id": old_id, "Image": old_image,
           "Mounts": [{"Destination": key, "RW": False}
                      for key in cutover.MOUNTS[cutover.WRITER]]}
    commands = []
    monkeypatch.setattr(cutover, "validate_existing", lambda name: (doc, {}))
    monkeypatch.setattr(cutover, "classifier_image_id", lambda image: image)
    def fake_run(argv, **kwargs):
        commands.append(argv)
        if drift == "after":
            doc["Id"] = "0"*64
        return SimpleNamespace(stdout="PREWRITE_OK", returncode=0)
    monkeypatch.setattr(cutover, "run", fake_run)
    if drift == "id":
        doc["Id"] = "0"*64
    elif drift == "image":
        doc["Image"] = "sha256:" + "0"*64
    elif drift == "mount":
        doc["Mounts"][0]["RW"] = True
    elif drift == "alias":
        new_image = cutover.IMAGE
    if drift:
        with pytest.raises(cutover.Blocked):
            cutover.candidate_source_probe(old_id, old_image, new_image)
        if drift != "after":
            assert commands == []
            return
    else:
        cutover.candidate_source_probe(old_id, old_image, new_image)
    assert len(commands) == 1
    argv = commands[0]
    assert argv[:3] == ["docker", "run", "--rm"]
    assert argv[argv.index("--volumes-from") + 1] == old_id + ":ro"
    assert argv[argv.index("--pull") + 1] == "never"
    assert "--read-only" in argv and new_image in argv and cutover.IMAGE not in argv
    assert "positive_duplicate_control" in argv[-1]


@pytest.mark.parametrize("failure", [None, "probe", "final"])
def test_guarded_prepare_orders_gates_and_never_promotes(monkeypatch, failure):
    expected = {cutover.RECEIVER: ("1"*64, "sha256:"+"2"*64),
                cutover.WRITER: ("3"*64, "sha256:"+"4"*64)}
    images = {cutover.RECEIVER: "sha256:"+"5"*64,
              cutover.WRITER: "sha256:"+"6"*64}
    ids = {cutover.RECEIVER: "7"*64, cutover.WRITER: "8"*64}
    events = []
    monkeypatch.setattr(cutover, "inspect", lambda name:
                        {"Id": "9"*64, "State": {"Running": True}})
    monkeypatch.setattr(cutover, "classifier_queue_preflight",
                        lambda *args: events.append("queue"))
    monkeypatch.setattr(cutover, "prepare_classifier_candidates",
                        lambda *args: events.append("images") or images)
    def proof(*args):
        assert args == (*expected[cutover.WRITER], images[cutover.WRITER])
        events.append("probe")
        if failure == "probe":
            raise cutover.Blocked("probe failure")
    monkeypatch.setattr(cutover, "candidate_source_probe", proof)
    def create(name, run_id, *args):
        assert args == (*expected[name], images[name])
        events.append("create:" + name)
        return ids[name]
    monkeypatch.setattr(cutover, "create_classifier_container_candidate", create)
    monkeypatch.setattr(cutover, "verify_classifier_originals",
                        lambda *args: events.append("originals"))
    def verify(name, *args):
        assert args == (*expected[name], ids[name], images[name])
        events.append("verify:" + name)
        if failure == "final":
            raise cutover.Blocked("final failure")
    monkeypatch.setattr(cutover, "verify_classifier_container_candidate", verify)
    monkeypatch.setattr(cutover, "classifier_image_hash", lambda image: "b"*64)
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected Docker mutation")
    monkeypatch.setattr(cutover, "run", unexpected)
    args = (Path("."), "1234567", expected, "a"*64, "b"*64)
    if failure:
        with pytest.raises(cutover.Blocked):
            cutover.prepare_guarded_classifier_release(*args)
        if failure == "probe":
            assert events == ["queue", "images", "probe"]
        else:
            assert events[-1] == "verify:" + cutover.RECEIVER
    else:
        assert cutover.prepare_guarded_classifier_release(*args) == (images, ids)
        assert events == ["queue", "images", "probe", "create:"+cutover.RECEIVER,
                          "create:"+cutover.WRITER, "originals",
                          "verify:"+cutover.RECEIVER, "verify:"+cutover.WRITER, "queue"]


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("failure", [None, "pending", "uncertain", "unexpected", "mount", "pg", "drift", "restart"])
def test_classifier_queue_probe_is_read_only_and_fails_closed(monkeypatch, running, failure):
    old_id = "1" * 64
    old_image = "sha256:" + "2" * 64
    doc = {
        "Id": old_id, "Image": old_image,
        "State": {"Running": running, "Restarting": False},
        "Config": {"User": "10001:10001", "Env": [
            key + "=" + value for key, value in cutover.REQUIRED_ENV[cutover.WRITER].items()
        ]},
        "HostConfig": {"NetworkMode": "host", "ReadonlyRootfs": True},
        "Mounts": [{"Destination": key, "RW": False}
                   for key in cutover.MOUNTS[cutover.WRITER]],
    }
    calls = []
    def inspect(name):
        assert name == old_id
        return doc
    def run(argv, **kwargs):
        calls.append(argv)
        if failure == "drift":
            doc["State"]["Running"] = not running
        return SimpleNamespace(
            stdout={"pending": "QUEUE_NOT_EMPTY", "uncertain": "QUEUE_NOT_EMPTY",
                    "unexpected": "unexpected"}.get(failure, "QUEUE_EMPTY"),
            returncode=0)
    monkeypatch.setattr(cutover, "inspect", inspect)
    monkeypatch.setattr(cutover, "classifier_image_id", lambda image: image)
    monkeypatch.setattr(cutover, "run", run)
    if failure == "mount":
        doc["Mounts"][0]["RW"] = True
    if failure == "pg":
        doc["Config"]["Env"].append("SERVICEIT_PG_HOST=other")
    if failure == "restart":
        doc["State"]["Restarting"] = True
    if failure:
        with pytest.raises(cutover.Blocked):
            cutover.classifier_queue_preflight(old_id, old_image, running=running)
    else:
        cutover.classifier_queue_preflight(old_id, old_image, running=running)
    if failure in {"mount", "pg", "restart"}:
        assert calls == []
        return
    assert len(calls) == 1
    argv = calls[0]
    assert argv[:3] == ["docker", "run", "--rm"]
    assert argv[argv.index("--volumes-from") + 1] == old_id + ":ro"
    assert argv[argv.index("--pull") + 1] == "never"
    assert "--read-only" in argv and old_image in argv
    assert "SET TRANSACTION READ ONLY" in argv[-1]
    assert "SHOW transaction_read_only" in argv[-1]
    assert "state='PENDING'" in argv[-1] and "state='POST_UNCERTAIN'" in argv[-1]
    assert "UPDATE " not in argv[-1] and "INSERT " not in argv[-1]


@pytest.fixture
def three_service_assembly(assembly):
    stage, expected, old, new, images, live, commands = assembly
    cid, iid = "3" * 64, "sha256:" + "5" * 64
    expected[cutover.CORE] = (cid, iid)
    live[cutover.CORE] = {"Id": cid, "Image": iid, "State": {"Running": True}}
    images[iid] = (iid, ["sha256:" + "7" * 64], old)
    return assembly


def test_three_service_candidates_are_independently_attested_without_activation(three_service_assembly):
    stage, expected, old, new, images, live, commands = three_service_assembly
    result = cutover.prepare_classifier_three_service_candidates(
        stage, "1234567", expected, old, new)
    assert set(result) == set(expected)
    assert len(set(result.values())) == 3
    for name, candidate in result.items():
        _, original = expected[name]
        assert images[candidate][1][:-1] == images[original][1]
        assert images[candidate][2] == new
        assert live[name]["Image"] == original
    assert {cmd[-2] for cmd in commands if cmd[1] == "tag"} == {
        identity[1] for identity in expected.values()}
    assert len([cmd for cmd in commands if cmd[1] == "build"]) == 3
    assert not any(cmd[1] in {"start", "stop", "rename", "rm", "compose", "create"}
                   for cmd in commands)


@pytest.mark.parametrize("drift", ["missing_core", "duplicate_id", "container",
                                    "image", "image_bytes", "not_running", "restarting"])
def test_coordinator_drift_blocks_all_three_builds(three_service_assembly, drift):
    stage, expected, old, new, images, live, commands = three_service_assembly
    name = cutover.CORE
    if drift == "missing_core":
        del expected[name]
    elif drift == "duplicate_id":
        expected[name] = (expected[cutover.WRITER][0], expected[name][1])
    elif drift == "container":
        live[name]["Id"] = "0" * 64
    elif drift == "image":
        live[name]["Image"] = "sha256:" + "0" * 64
    elif drift == "image_bytes":
        iid = expected[name][1]
        _, layers, _ = images[iid]
        images[iid] = (iid, layers, "b" * 64)
    elif drift == "not_running":
        live[name]["State"]["Running"] = False
    else:
        live[name]["State"]["Restarting"] = True
    with pytest.raises(cutover.Blocked):
        cutover.prepare_classifier_three_service_candidates(stage, "1234567", expected, old, new)
    assert not any(cmd[1] in {"tag", "build", "start", "stop", "rename", "rm", "compose", "create"}
                   for cmd in commands)


def test_coordinator_runtime_config_drift_blocks_three_service_preparation(
        three_service_assembly, monkeypatch):
    stage, expected, old, new, _, _, commands = three_service_assembly
    original_run = cutover.run

    def altered_run(argv, **kwargs):
        result = original_run(argv, **kwargs)
        if "{{json .Config}}" in argv and argv[-1] == "sha256:" + "7" * 64:
            config = json.loads(result.stdout)
            config["Entrypoint"] = ["unexpected"]
            result.stdout = json.dumps(config)
        return result

    monkeypatch.setattr(cutover, "run", altered_run)
    with pytest.raises(cutover.Blocked, match="CLASSIFIER_CANDIDATE_CONFIG_DRIFT"):
        cutover.prepare_classifier_three_service_candidates(stage, "1234567", expected, old, new)
    assert not any(cmd[1] in {"start", "stop", "rename", "rm", "compose", "create"}
                   for cmd in commands)
