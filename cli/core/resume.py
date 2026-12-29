import argparse
import os
import subprocess
import sys
import time

from cli.core import (
    compose_invocation,
    config,
    die,
    do_api,
    ensure_shared_network,
    is_shared,
    load_env,
    scp_file,
    shared_network,
    shared_network_compose_flag,
    ssh_cmd,
)
from cli.core.secret_files import (
    check_droplet_secret_files,
    find_secret_files,
    push_secret_files,
)


def run(args: argparse.Namespace) -> None:
    cfg = config()
    state_file = cfg.project_dir / ".pause-state"

    if not state_file.exists():
        die(".pause-state not found — nothing to resume.\n"
            "Run 'python3 -m cli pause' first to create a snapshot.")

    load_env()

    # Parse pause state
    state = {}
    for line in state_file.read_text().splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            state[k.strip()] = v.strip()

    snapshot_id = state["SNAPSHOT_ID"]
    snapshot_name = state["SNAPSHOT_NAME"]
    reserved_ip = state["RESERVED_IP"]
    region = state["DROPLET_REGION"]

    # Before the droplet is created: these exit on a missing or invalid setting.
    if is_shared() and not shared_network():
        die("SHARED_NETWORK must be set (in .env or .env.droplet) when "
            "DEPLOY_MODE=shared — it names the Docker network shared with "
            "the host project.")
    compose_env, compose_files = compose_invocation()
    droplet_size = cfg.droplet_size()
    find_secret_files()

    print(f"Resuming from snapshot: {snapshot_name} ({snapshot_id})")
    print(f"  Region: {region}")
    print(f"  Reserved IP: {reserved_ip}")
    print(f"  Droplet size: {droplet_size}")

    # 1. Find SSH key on DigitalOcean
    print("Looking up SSH key...")
    data = do_api("GET", "/account/keys")
    keys = [k for k in data["ssh_keys"] if cfg.project_name in k["name"].lower()]
    ssh_keys_param = []
    if keys:
        ssh_keys_param = [keys[0]["id"]]
        print(f"  SSH key ID: {keys[0]['id']}")
    else:
        print(f"  Warning: No '{cfg.project_name}' SSH key found on DigitalOcean.")
        print("  You may need to add your SSH key manually after creation.")

    # 2. Create droplet from snapshot
    print("Creating droplet from snapshot...")
    data = do_api("POST", "/droplets", {
        "name": cfg.project_name,
        "region": region,
        "size": droplet_size,
        "image": int(snapshot_id),
        "ssh_keys": ssh_keys_param,
    })
    droplet_id = data["droplet"]["id"]
    if not droplet_id:
        die("Failed to create droplet.")
    print(f"  Droplet ID: {droplet_id}")

    try:
        print("  Waiting for droplet to boot...")
        for _ in range(60):
            data = do_api("GET", f"/droplets/{droplet_id}")
            if data["droplet"]["status"] == "active":
                break
            time.sleep(3)
        else:
            die("Droplet did not become active in time.")
        print("  Droplet is active.")

        # 3. Assign reserved IP
        print(f"Assigning reserved IP {reserved_ip}...")
        do_api("POST", f"/reserved_ips/{reserved_ip}/actions", {
            "type": "assign",
            "droplet_id": droplet_id,
        })
        time.sleep(5)

        # 4. Sync .env and restart
        print("Syncing .env and restarting containers...")
        env_file = cfg.project_dir / ".env"
        for _ in range(10):
            try:
                scp_file(env_file, f"{cfg.remote_dir}/.env", reserved_ip, strict_host_check=False)
                break
            except subprocess.CalledProcessError:
                time.sleep(5)
        else:
            die("Could not push .env to droplet after 10 attempts.")

        compose_cmd = (
            f"cd {cfg.remote_dir} && {compose_env}"
            f"docker compose {compose_files}up -d --force-recreate"
        )
        relays_env = cfg.project_dir / ".env.relays"
        if relays_env.exists():
            scp_file(relays_env, f"{cfg.remote_dir}/.env.relays", reserved_ip,
                     strict_host_check=False)
        if shared_network_compose_flag():
            # SHARED_NETWORK may have been set after the snapshot was taken.
            scp_file(
                cfg.project_dir / "docker-compose.shared-network.yml",
                f"{cfg.remote_dir}/docker-compose.shared-network.yml",
                reserved_ip, strict_host_check=False,
            )
        check_droplet_secret_files(reserved_ip, strict_host_check=False)
        push_secret_files(reserved_ip, strict_host_check=False)
        ensure_shared_network(reserved_ip, strict_host_check=False)
        result = ssh_cmd(reserved_ip, compose_cmd, strict_host_check=False, capture=True)
        for line in result.stdout.strip().splitlines()[-5:]:
            print(f"  {line}")

        # 5. Delete snapshot
        print(f"Deleting snapshot {snapshot_id}...")
        do_api("DELETE", f"/snapshots/{snapshot_id}")

        # 6. Clean up
        state_file.unlink()
    except BaseException as exc:  # Ctrl-C and a lost connection too; always raised again.
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            # The output of the start command is captured: nothing has shown it yet.
            print(exc.stderr, file=sys.stderr)
        print(f"Droplet {droplet_id} was created, but resume did not finish: its services "
              "may be stopped, or still run with the settings from before the pause. "
              "Do not run resume a second time: it would create another droplet. Solve "
              "the problem, check on DigitalOcean that the droplet is active and has the "
              f"reserved IP {reserved_ip}, run sync, then delete .pause-state and the "
              f"snapshot {snapshot_name}.", file=sys.stderr)
        raise

    print()
    print("=" * 44)
    print("  Resumed successfully!")
    print("=" * 44)
    print()
    print(f"  Droplet ID:   {droplet_id}")
    print(f"  Reserved IP:  {reserved_ip}")
    print("  Snapshot deleted (no longer billed)")
    if cfg.post_resume_message:
        print()
        msg = cfg.post_resume_message.format_map(os.environ)
        print(f"  {msg}")
    print()
    print("=" * 44)
