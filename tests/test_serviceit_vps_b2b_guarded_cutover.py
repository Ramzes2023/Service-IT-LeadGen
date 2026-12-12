"""Cutover regression: rollback must not depend on a Docker commit of live containers."""
from __future__ import annotations

import importlib.util
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy/serviceit-vps-b2b-guarded-cutover.py"


def load_cutover():
    spec = importlib.util.spec_from_file_location("serviceit_b2b_guarded_cutover", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prepare(monkeypatch, tmp_path, *, rollback_name_exists=False):
    module = load_cutover()
    module_path = tmp_path / "serviceit/staging/b2b-direct-image-42791235235/source/leadpilot"
    module_path.mkdir(parents=True)
    (module_path / "serviceit_b2b_positive_control.py").write_text("# staged", encoding="utf8")
    monkeypatch.setattr(module.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(module.os, "geteuid", lambda: 10001)
    monkeypatch.setenv("SERVICEIT_B2B_DEPLOY_RUN_ID", "42795485559")
    core = {"Id": "original-core", "State": {"Running": True}}
    receiver = {"Id": "original-receiver", "Image": "sha256:" + "1" * 64,
                "State": {"Running": True}}
    writer = {"Id": "original-writer", "Image": "sha256:" + "2" * 64,
              "State": {"Running": True}}
    objects = {module.CORE: core, module.RECEIVER: receiver, module.WRITER: writer}
    def lookup(name_or_id):
        if name_or_id in objects:
            return name_or_id
        return next(key for key, doc in objects.items() if doc["Id"] == name_or_id)

    def fake_inspect(name):
        return copy.deepcopy(objects[lookup(name)])

    monkeypatch.setattr(module, "inspect", fake_inspect)
    monkeypatch.setattr(module, "validate_existing",
                        lambda name: (fake_inspect(name), {}))
    monkeypatch.setattr(module, "source_probe", lambda: None)
    monkeypatch.setattr(module, "check_receiver", lambda: None)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(stdout="sha256:" + "f" * 64, returncode=0)
        if args[:4] == ["docker", "inspect", "--type", "container"]:
            try:
                doc = fake_inspect(args[4])
            except (KeyError, StopIteration):
                return SimpleNamespace(stdout="", returncode=0 if rollback_name_exists else 1)
            return SimpleNamespace(stdout=json.dumps([doc]), returncode=0)
        if args[:2] == ["docker", "rename"]:
            old, new = lookup(args[2]), args[3]
            assert new not in objects
            objects[new] = objects.pop(old)
        elif args[:2] in (["docker", "stop"], ["docker", "start"]):
            objects[lookup(args[-1])]["State"]["Running"] = args[1] == "start"
        elif args[:2] == ["docker", "rm"]:
            del objects[lookup(args[-1])]
        elif args[:3] == ["docker", "run", "-d"]:
            name = args[args.index("--name") + 1]
            assert name not in objects
            candidate_id = ("a" if name == module.RECEIVER else "b") * 64
            objects[name] = {"Id": candidate_id, "Image": "sha256:" + "f" * 64,
                             "State": {"Running": True}}
            return SimpleNamespace(stdout=candidate_id, returncode=0)
        else:
            pytest.fail(f"unexpected fake Docker command: {args[:3]}")
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(module, "run", fake_run)
    return module, calls


def test_guarded_promotion_preserves_original_containers_without_docker_commit(
    monkeypatch, tmp_path, capsys
):
    module, calls = prepare(monkeypatch, tmp_path)
    assert module.main() == 0
    started = [args[args.index("--name") + 1] for args in calls
               if args[:3] == ["docker", "run", "-d"]]
    assert started == [module.RECEIVER, module.WRITER]
    for name, old_id, candidate_id in (
        (module.RECEIVER, "original-receiver", "a" * 64),
        (module.WRITER, "original-writer", "b" * 64),
    ):
        backup = name.replace("-1", "-rollback-42795485559")
        assert module.inspect(backup)["Id"] == old_id
        assert module.inspect(backup)["State"]["Running"] is False
        assert module.inspect(name)["Id"] == candidate_id
        assert module.inspect(name)["State"]["Running"] is True
    assert all(args[:2] != ["docker", "commit"] for args in calls)
    assert any(args[:2] == ["docker", "rename"] for args in calls)
    assert "B2BLIVE_ORIGINAL_CONTAINERS_READY=YES" in capsys.readouterr().out


def test_preexisting_rollback_name_blocks_before_mutations(monkeypatch, tmp_path):
    module, calls = prepare(monkeypatch, tmp_path, rollback_name_exists=True)
    with pytest.raises(module.Blocked, match="ROLLBACK_NAME_ALREADY_EXISTS"):
        module.main()
    assert not any(args[:2] in (["docker", "rename"], ["docker", "stop"],
                                 ["docker", "commit"]) for args in calls)


def test_failed_promotion_calls_rollback_on_preserved_containers(
    monkeypatch, tmp_path, capsys
):
    module, calls = prepare(monkeypatch, tmp_path)
    original_start = module.start_new

    def fail_writer(name, former, variables, candidates):
        if name == module.WRITER:
            raise module.Blocked("NEW_CONTAINER_NOT_RUNNING")
        original_start(name, former, variables, candidates)

    monkeypatch.setattr(module, "start_new", fail_writer)
    assert module.main() == 2
    assert module.inspect(module.RECEIVER)["Id"] == "original-receiver"
    assert module.inspect(module.WRITER)["Id"] == "original-writer"
    assert module.inspect(module.RECEIVER)["State"]["Running"] is True
    assert module.inspect(module.WRITER)["State"]["Running"] is True
    assert [args for args in calls if args[:2] == ["docker", "rm"]] == [
        ["docker", "rm", "-f", "a" * 64]
    ]
    assert all(args[:2] != ["docker", "commit"] for args in calls)
    assert "B2BLIVE_ROLLBACK=YES" in capsys.readouterr().out
