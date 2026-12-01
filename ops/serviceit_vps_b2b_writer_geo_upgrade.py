#!/usr/bin/env python3
"""Guarded one-file B2B writer geography overlay.

Never weaken the existing Moscow-only policy. Verify the signed real controls
and duplicate witness read-only before swapping only the writer. Preserve the
exact original stopped writer and its image as the versioned rollback.
"""
from __future__ import annotations
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

WRITER = "serviceit-b2b-vps-writer-1"
RECEIVER = "serviceit-b2b-vps-receiver-1"
CORE = "serviceit-leadgen-vps-coordinator-1"
MODULE = "serviceit_b2b_moscow_geo.py"
# Actual installed source attested by read-only run 46519107759.
OLD_SOURCE_SHA = "c54d5225eb5c1262404d8610b4659fcff912ffa13d994bd8988f971151007fcf"
# Exact identities independently attested in read-only run 46554551356.
ATTESTED_IMAGE_ID = "sha256:c5e9ed92599364e5d9bc812239251292ed85cbae9a6bce5bef735ad54e116b68"
ATTESTED_WRITER_ID = "1dacadbf488ed826e627838023b06418c9c3fed022748c0f6b7e46cf373713a4"
GEO_FLAG = "SERVICEIT_B2B_MOSCOW_ONLY_ENABLED"
CONTROLS = {
    "4677923": "MOSCOW", "4679263": "MOSCOW", "4677837": "OUTSIDE",
    "4701187": "MOSCOW", "4699964": "MOSCOW",
}
ALLOWED = {
    "SERVICEIT_PG_HOST", "SERVICEIT_PG_PORT", "SERVICEIT_PG_DB",
    "SERVICEIT_PG_USER", "SERVICEIT_PG_PASSWORD_FILE",
    "SERVICEIT_VPS_B2B_RECEIVER_ENABLED", "SERVICEIT_VPS_B2B_WRITER_ENABLED",
    "SERVICEIT_VPS_B2B_GH_WRITERS_DISABLED_ACK",
    "SERVICEIT_VPS_INTAKE_ENABLED", "SERVICEIT_BITRIX_WEBHOOK_FILE",
    "SERVICEIT_VPS_WRITER_MODE", "SERVICEIT_VPS_CUTOVER_AUTHORIZED",
    "SERVICEIT_VPS_OLD_GH_WRITERS_DISABLED_ACK",
    "SERVICEIT_VPS_POLL_ENABLED", "SERVICEIT_AI_PROVIDER",
    "SERVICEIT_WORKER_MODEL_PRIVACY_APPROVED",
    "SERVICEIT_ROUTERAI_PRIVACY_APPROVED",
    "SERVICEIT_VPS_NATIVE_ACTIVATION_UTC",
    "SERVICEIT_B2B_MOSCOW_ONLY_ENABLED",
}
EXPECTED = {
    GEO_FLAG: "YES",
    "SERVICEIT_VPS_B2B_RECEIVER_ENABLED": "YES",
    "SERVICEIT_VPS_B2B_WRITER_ENABLED": "YES",
    "SERVICEIT_VPS_B2B_GH_WRITERS_DISABLED_ACK": "YES",
    "SERVICEIT_VPS_WRITER_MODE": "LIVE",
    "SERVICEIT_VPS_CUTOVER_AUTHORIZED": "YES",
    "SERVICEIT_VPS_POLL_ENABLED": "YES",
    "SERVICEIT_AI_PROVIDER": "routerai",
    "SERVICEIT_PG_PASSWORD_FILE": "/run/secrets/serviceit_pg_password",
    "SERVICEIT_BITRIX_WEBHOOK_FILE": "/run/secrets/serviceit_bitrix_webhook",
}
class Blocked(Exception):
    pass

def need(ok, code):
    if not ok:
        raise Blocked(code)

def run(argv, *, timeout=180, check=True, cwd=None):
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=timeout, text=True,
                           cwd=cwd, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise Blocked("COMMAND_UNAVAILABLE_OR_TIMEOUT") from None
    if check and p.returncode != 0:
        kind = str(argv[1]).upper().replace("-", "_") if len(argv)>1 else "UNKNOWN"
        kind = kind if re.fullmatch(r"[A-Z_]{2,24}",kind) else "UNKNOWN"
        raise Blocked("COMMAND_" + kind + "_FAILED")
    return p

def output(argv):
    return run(argv).stdout.strip()

def inspect(name):
    info = json.loads(output(["docker", "inspect", "--type", "container", name]))
    need(isinstance(info, list) and len(info) == 1, "CONTAINER_INSPECT_UNVERIFIED")
    return info[0]

def running(name):
    info = inspect(name)
    need(info["State"]["Running"] is True, "CORE_OR_SOURCE_NOT_RUNNING")
    return info

def env_of(info):
    rows = info.get("Config", {}).get("Env", [])
    need(isinstance(rows, list), "B2B_ENV_INVALID")
    env = dict(x.split("=", 1) for x in rows if isinstance(x, str) and "=" in x)
    for key, value in EXPECTED.items():
        need(env.get(key) == value, "B2B_PRODUCTION_GATES_DRIFT")
    safe = {key:env[key] for key in ALLOWED if key in env}
    for key, value in safe.items():
        need(len(value) < 256 and "\n" not in value and "\r" not in value,
             "B2B_ENV_UNSAFE")
        if key.endswith("_FILE"):
            need(value.startswith("/run/secrets/serviceit_"),
                 "B2B_SECRET_PATH_UNEXPECTED")
    return safe

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def smoke(image):
    code = (
        "from leadpilot.serviceit_vps_b2b_bridge import INTERVAL_SECONDS;"
        "from leadpilot.serviceit_b2b_moscow_geo import classify_location_lines;"
        "from leadpilot.b2b_email_opportunity_bridge import classify_services;"
        "assert INTERVAL_SECONDS==300;"
        "assert classify_location_lines(['Место поставки: Москва'])=='MOSCOW';"
        "assert 'LICENSES' in classify_services('Приобретение лицензий Teams (продление)');"
        "assert 'CLOUD' in classify_services('Доступ к облачным сервисам');"
        "print('B2B_WRITER_OVERLAY_SMOKE_PASS')"
    )
    got = run(["docker","run","--rm","--network","none","--user","10001:10001",
               "--read-only","--entrypoint","python",image,"-B","-c",code],
              timeout=90).stdout.strip()
    need(got == "B2B_WRITER_OVERLAY_SMOKE_PASS", "B2B_OVERLAY_SMOKE_FAILED")

def require_control_results(status, rc):
    need(rc == 0 and status.get("GEO_CRM_WRITES") == "0"
         and status.get("GEO_PG_WRITES") == "0", "GEO_READONLY_CANARY_FAILED")
    need(all(status.get("GEO_SAMPLE_" + key) == expected
             for key, expected in CONTROLS.items()), "GEO_MOSCOW_PROOF_MISSING")


def canary(image, env, source):
    code = """
import json,os,httpx
from leadpilot.serviceit_vps_pg_queue import db
from leadpilot.serviceit_b2b_moscow_geo import check_public_procurement_location
samples=('4677923','4679263','4677837','4701187','4699964')
with db(dict(os.environ)) as conn, conn.transaction():
    conn.execute('SET TRANSACTION READ ONLY')
    rows=conn.execute('SELECT source_id,notice_json FROM serviceit_vps_b2b_inbox '
      'WHERE source_id=ANY(%s)',([f'B2B-CENTER-{x}' for x in samples],)).fetchall()
assert len(rows)==len(samples)
assert {str(key).rsplit('-',1)[-1] for key,_ in rows}==set(samples)
with httpx.Client(trust_env=False, follow_redirects=False, timeout=12) as client:
    for key,notice in rows:
        if not isinstance(notice,dict):
            notice=json.loads(notice)
        decision=check_public_procurement_location(notice,client)
        assert decision in ('MOSCOW','OUTSIDE','MIXED','UNKNOWN')
        print('GEO_SAMPLE_'+str(key).rsplit('-',1)[-1]+'='+decision)
print('GEO_CRM_WRITES=0')
print('GEO_PG_WRITES=0')
"""
    args = ["docker","run","--rm","--network","host",
            "--user","10001:10001","--read-only",
            "--security-opt","no-new-privileges","--cap-drop","ALL",
            "--volumes-from",source+":ro"]
    for key in sorted(env):
        if key.startswith("SERVICEIT_PG_"):
            args += ["--env",key+"="+env[key]]
    args += ["--entrypoint","python",image,"-B","-c",code]
    p=run(args,timeout=240,check=False)
    status={}
    for line in p.stdout.splitlines():
        if re.fullmatch(r"GEO_(?:SAMPLE_[0-9]{5,12}|CRM_WRITES|PG_WRITES)=[A-Z0-9]+",line):
            k,v=line.split("=",1)
            need(k not in status,"GEO_DUPLICATE_CONTROL_RESULT")
            status[k]=v
            print(line,flush=True)
    require_control_results(status,p.returncode)
    print("B2B_GEO_MOSCOW_PROOF=YES",flush=True)


def source_probe(image):
    # Existing read-only positive duplicate witness; no CRM mutation.
    code = "\n".join((
        "import os,httpx",
        "from leadpilot.serviceit_b2b_positive_control import positive_duplicate_control",
        "from leadpilot.serviceit_vps_pg_queue import secret_file",
        "from leadpilot.bitrix_metadata_audit import validate_webhook",
        "base=validate_webhook(secret_file(dict(os.environ),'SERVICEIT_BITRIX_WEBHOOK'))",
        "with httpx.Client(trust_env=False,follow_redirects=False,timeout=20) as client:",
        "    assert positive_duplicate_control(client,base)",
        "print('PREWRITE_OK')",
    ))
    p=run(["docker","run","--rm","--network","host","--user","10001:10001",
           "--read-only","--security-opt","no-new-privileges","--cap-drop","ALL",
           "--volumes-from",WRITER+":ro","--env",
           "SERVICEIT_BITRIX_WEBHOOK_FILE=/run/secrets/serviceit_bitrix_webhook",
           "--entrypoint","python",image,"-B","-c",code],timeout=90)
    need(p.stdout.strip()=="PREWRITE_OK","PREWRITE_SOURCE_ID_UNVERIFIED")
    print("B2B_GEO_DUPLICATE_WITNESS=YES",flush=True)


def module_hash(name):
    value=output(["docker","exec",name,"sha256sum","/app/leadpilot/"+MODULE]).split()
    need(len(value)==2 and re.fullmatch(r"[a-f0-9]{64}",value[0]),
         "WRITER_SOURCE_HASH_INVALID")
    return value[0]


def image_hash(image):
    code=("import hashlib;from pathlib import Path;"
          "print(hashlib.sha256(Path('/app/leadpilot/"+MODULE+"').read_bytes()).hexdigest())")
    value=output(["docker","run","--rm","--network","none","--user","10001:10001",
                  "--read-only","--cap-drop","ALL","--entrypoint","python",image,"-B","-c",code])
    need(re.fullmatch(r"[a-f0-9]{64}",value),"IMAGE_SOURCE_HASH_INVALID")
    return value


def all_env(doc):
    rows=doc.get("Config",{}).get("Env",[])
    need(isinstance(rows,list) and all(isinstance(x,str) and "=" in x for x in rows),
         "CONTAINER_ENV_INVALID")
    values=dict(x.split("=",1) for x in rows)
    need(len(values)==len(rows),"CONTAINER_ENV_DUPLICATE")
    return values


def verify_env_reconstruction(old,image_config,env):
    # Only the existing safe runtime allowlist may be passed on the command
    # line. If any other runtime override would be lost, fail before cutover.
    expected=all_env(image_config)
    expected.update(env)
    need(expected==all_env(old),"WRITER_UNREVIEWED_ENV_DRIFT")
    need(env.get(GEO_FLAG)=="YES","MOSCOW_GATE_NOT_STRICT")


def rollback(name,backup,old_id):
    # Do not delete the original even after an uncertain rename/stop result.
    try:
        if run(["docker","inspect","--type","container",backup],check=False).returncode==0:
            need(inspect(backup)["Id"]==old_id,"ROLLBACK_ORIGINAL_ID_MISMATCH")
            if run(["docker","inspect","--type","container",name],check=False).returncode==0:
                need(inspect(name)["Id"]!=old_id,"ROLLBACK_NAME_CONFLICT")
                run(["docker","rm","-f",name])
            run(["docker","rename",backup,name])
        restored=inspect(name)
        need(restored["Id"]==old_id,"ROLLBACK_ORIGINAL_ID_MISMATCH")
        if not restored["State"]["Running"]:
            run(["docker","start",name])
        return running(name)["Id"]==old_id and env_of(inspect(name)).get(GEO_FLAG)=="YES"
    except Exception:
        return False


def main(argv):
    need(len(argv)==3,"RELEASE_ARGS_INVALID")
    run_id,script_sha,file_sha=argv
    need(re.fullmatch(r"[0-9]{7,16}",run_id) is not None
         and all(re.fullmatch(r"[0-9a-f]{64}",x) for x in (script_sha,file_sha)),
         "RELEASE_CHECKSUM_ARGUMENTS_INVALID")
    need(os.geteuid()!=0,"NONROOT_REQUIRED")
    stage=Path.home()/f"serviceit/staging/b2b-writer-geo-{run_id}"
    need(stage.is_dir() and not stage.is_symlink(),"RELEASE_STAGE_INVALID")
    for path,want in ((stage/"promote.py",script_sha),(stage/MODULE,file_sha)):
        need(path.is_file() and not path.is_symlink() and sha(path)==want,
             "RELEASE_FILE_HASH_DRIFT")
    lock=Path.home()/"serviceit/config/.serviceit-five-minute-activate.lock"
    need(not lock.is_symlink() and lock.parent.is_dir(),"RELEASE_LOCK_INVALID")
    with lock.open("a") as guard:
        fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        promote(stage,run_id,file_sha)


def require_empty_pending_queue(name):
    # db() uses autocommit. SET TRANSACTION outside an explicit transaction
    # only warns and does not establish a read-only snapshot.
    code = "\n".join((
        "import os",
        "from leadpilot.serviceit_vps_pg_queue import db",
        "with db(dict(os.environ)) as con, con.transaction():",
        "    con.execute('SET TRANSACTION READ ONLY')",
        "    assert con.execute('SHOW transaction_read_only').fetchone()[0] == 'on'",
        "    print(con.execute(\"SELECT count(*) FROM serviceit_vps_b2b_inbox WHERE state='PENDING'\").fetchone()[0])",
    ))
    backlog = run(["docker", "exec", name, "python", "-B", "-c", code],
                  timeout=40, check=False)
    need(backlog.returncode == 0 and backlog.stdout.strip() == "0",
         "B2B_PENDING_QUEUE_NONEMPTY_NO_SWAP")


def require_attested_original(info):
    need(info.get("Id") == ATTESTED_WRITER_ID
         and info.get("Image") == ATTESTED_IMAGE_ID,
         "B2B_ATTESTED_ORIGINAL_CHANGED")


def promote(stage,run_id,file_sha):
    print("B2B_GEO_STAGE=SOURCE_INSPECT",flush=True)
    core=running(CORE)
    receiver=running(RECEIVER)
    old=running(WRITER)
    require_attested_original(old)
    need(old["Config"]["User"]=="10001:10001"
         and old["HostConfig"]["NetworkMode"]=="host"
         and old["HostConfig"]["ReadonlyRootfs"] is True,
         "OLD_WRITER_ISOLATION_DRIFT")
    mounts={m["Destination"] for m in old.get("Mounts",[])}
    need({"/run/secrets/serviceit_pg_password","/run/secrets/serviceit_bitrix_webhook"}<=mounts,
         "OLD_WRITER_SECRET_MOUNTS_MISSING")
    env=env_of(old)
    need(module_hash(WRITER)==OLD_SOURCE_SHA,"WRITER_SOURCE_DRIFT")
    image_id=old["Image"]
    need(re.fullmatch(r"sha256:[a-f0-9]{64}",image_id),"OLD_IMAGE_ID_INVALID")
    images=json.loads(output(["docker","image","inspect",image_id]))
    need(len(images)==1 and images[0]["Id"]==image_id,"OLD_IMAGE_ID_MISMATCH")
    verify_env_reconstruction(old,images[0],env)
    need(image_hash(image_id)==OLD_SOURCE_SHA,"OLD_IMAGE_SOURCE_DRIFT")
    print("B2B_GEO_OLD_IMAGE_VALIDATED=YES",flush=True)

    # Build exactly one file, on the attested local original image. No pull.
    base="serviceit-b2b-geo-base:"+run_id
    new_image="serviceit-b2b-writer:moscow-"+run_id
    run(["docker","tag",image_id,base])
    need(output(["docker","image","inspect","-f","{{.Id}}",base])==image_id,
         "LOCAL_BASE_TAG_DRIFT")
    context=stage/"build"
    context.mkdir(mode=0o700)
    (context/MODULE).write_bytes((stage/MODULE).read_bytes())
    need(sha(context/MODULE)==file_sha,"BUILD_CONTEXT_HASH_DRIFT")
    (context/"Dockerfile").write_text("FROM "+base+"\nCOPY --chmod=0644 "+MODULE+
                                       " /app/leadpilot/"+MODULE+"\n")
    run(["docker","build","--network","none","--pull=false","--tag",new_image,
         str(context)],timeout=300)
    candidate_id=output(["docker","image","inspect","-f","{{.Id}}",new_image])
    need(re.fullmatch(r"sha256:[a-f0-9]{64}",candidate_id)
         and image_hash(candidate_id)==file_sha,"CANDIDATE_IMAGE_SOURCE_DRIFT")
    smoke(candidate_id)
    canary(candidate_id,env,WRITER)
    source_probe(candidate_id)

    require_empty_pending_queue(WRITER)
    backup=WRITER+"-pre-geo-"+run_id
    need(run(["docker","inspect","--type","container",backup],check=False).returncode!=0,
         "B2B_ROLLBACK_NAME_CONFLICT")
    need(running(WRITER)["Id"]==old["Id"] and running(WRITER)["Image"]==image_id
         and module_hash(WRITER)==OLD_SOURCE_SHA and env_of(inspect(WRITER))==env
         and running(RECEIVER)["Id"]==receiver["Id"] and running(CORE)["Id"]==core["Id"],
         "B2B_SOURCE_CHANGED_DURING_STAGE")
    need(output(["docker","image","inspect","-f","{{.Id}}",base])==image_id
         and output(["docker","image","inspect","-f","{{.Id}}",new_image])==candidate_id,
         "B2B_IMAGE_TAG_CHANGED")

    # Persist only non-secret identity metadata. The exact original container
    # is the rollback snapshot (not a recreated container or database reset).
    snapshot={"writer_id":old["Id"],"writer_image":image_id,
              "candidate_image":candidate_id,"old_source":OLD_SOURCE_SHA,
              "new_source":file_sha,"rollback_container":backup,
              "receiver_id":receiver["Id"],"core_id":core["Id"]}
    with (stage/"rollback.json").open("x",encoding="utf-8") as manifest:
        os.chmod(manifest.name,0o600)
        json.dump(snapshot,manifest,sort_keys=True)
        manifest.flush()
        os.fsync(manifest.fileno())
    print("B2B_GEO_ROLLBACK_MANIFEST=YES",flush=True)
    try:
        # Rename first, so even a failed stop can restore the original name.
        run(["docker","rename",WRITER,backup])
        need(inspect(backup)["Id"]==old["Id"],"ROLLBACK_SNAPSHOT_ID_DRIFT")
        run(["docker","stop","--time","20",backup],timeout=40)
        need(inspect(backup)["State"]["Running"] is False,"ORIGINAL_WRITER_NOT_STOPPED")
        print("B2B_GEO_ROLLBACK_SNAPSHOT=YES",flush=True)
        args=["docker","run","-d","--name",WRITER,"--restart","unless-stopped",
              "--network","host","--user","10001:10001","--read-only",
              "--init","--tmpfs","/tmp:size=32m,mode=1777",
              "--security-opt","no-new-privileges","--cap-drop","ALL",
              "--pids-limit","128","--memory","400m","--volumes-from",backup]
        for key in sorted(env):
            args+=["--env",key+"="+env[key]]
        args+=["--entrypoint","python",candidate_id,"-m","leadpilot.serviceit_vps_b2b_bridge"]
        run(args,timeout=50)
        time.sleep(4)
        now=running(WRITER)
        need(now["Image"]==candidate_id and module_hash(WRITER)==file_sha
             and all_env(now)==all_env(old) and env_of(now)==env,
             "B2B_NEW_WRITER_IDENTITY_DRIFT")
        verify=run(["docker","exec",WRITER,"python","-B","-c",
                    "import os;"
                    "from leadpilot.serviceit_vps_b2b_bridge import enabled,INTERVAL_SECONDS;"
                    "assert enabled(dict(os.environ),writer=True);"
                    "assert os.environ.get('SERVICEIT_B2B_MOSCOW_ONLY_ENABLED')=='YES';"
                    "assert INTERVAL_SECONDS==300;"
                    "print('WRITER_RESTART_PASS')"],timeout=30)
        need(verify.stdout.strip()=="WRITER_RESTART_PASS","B2B_NEW_WRITER_POSTREAD_FAILED")
        need(running(RECEIVER)["Id"]==receiver["Id"] and running(CORE)["Id"]==core["Id"],
             "NEIGHBOR_CONTAINER_CHANGED")
    except Exception:
        print("B2B_GEO_ROLLBACK="+("YES" if rollback(WRITER,backup,old["Id"]) else "FAILED"),flush=True)
        raise
    print("B2B_GEO_WRITER_DEPLOYED=YES",flush=True)
    print("B2B_GEO_RECEIVER_UNCHANGED=YES",flush=True)
    print("B2B_GEO_CORE_UNTOUCHED=YES",flush=True)
    print("B2B_GEO_MOSCOW_ONLY_ENABLED=YES",flush=True)
    print("B2B_GEO_CRM_WRITES_BY_INSTALLER=NO",flush=True)


if __name__=="__main__":
    try:
        main(sys.argv[1:])
    except Blocked as e:
        print("B2B_GEO_DEPLOY_BLOCKED="+str(e),flush=True)
        raise SystemExit(2) from None
    except Exception as e:
        print("B2B_GEO_DEPLOY_ERROR="+type(e).__name__.upper(),flush=True)
        raise SystemExit(2) from None
