#!/usr/bin/env python3
import argparse
import json
import sqlite3
import subprocess

def unbind(db, device):
    with db:
        return db.execute("DELETE FROM devices WHERE id=?", (device,)).rowcount == 1

def main():
    parser = argparse.ArgumentParser(description="管理 Loom 的固定设备绑定")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="列出已绑定设备")
    remove = actions.add_parser("unbind", help="按完整设备 ID 解绑")
    remove.add_argument("device_id")
    args = parser.parse_args()
    db = sqlite3.connect("file:/var/lib/loom-mobile/loom.sqlite3?mode=rw", uri=True)
    try:
        if args.action == "list":
            for device, label in db.execute("SELECT id,label FROM devices ORDER BY rowid"):
                print(device, json.dumps(label, ensure_ascii=True))
        elif unbind(db, args.device_id):
            subprocess.run(["systemctl","kill","--kill-whom=main","--signal=SIGUSR1","loom-mobile.service"],check=True)
            print("设备已解绑")
        else:
            parser.exit(1, "找不到该设备 ID\n")
    finally:
        db.close()

if __name__ == "__main__":
    main()
