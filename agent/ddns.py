#!/usr/bin/env python3
"""Tencent Cloud DNSPod DDNS for the campus accelerator.

Uses the official Tencent Cloud Python SDK. Only updates the A record when the
local address changes; secrets are read from the systemd EnvironmentFile.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

from tencentcloud.common import credential
from tencentcloud.common.exception.tencent_cloud_sdk_exception import TencentCloudSDKException
from tencentcloud.common.profile.client_profile import ClientProfile
from tencentcloud.common.profile.http_profile import HttpProfile
from tencentcloud.dnspod.v20210323 import dnspod_client, models


def env(name, default=""):
    value = os.environ.get(name, default)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def local_ip(interface):
    configured = env("DDNS_IP")
    if configured:
        return configured
    if env("DDNS_USE_PUBLIC") == "1":
        with urllib.request.urlopen("https://api.ipify.org", timeout=10) as response:
            return response.read().decode("ascii").strip()
    output = subprocess.check_output(
        ["ip", "-4", "-o", "addr", "show", "dev", interface], text=True,
    )
    for token in output.split():
        if token.count(".") == 3:
            return token.split("/", 1)[0]
    raise RuntimeError(f"接口 {interface} 没有 IPv4 地址")


def state_path():
    return Path(env("DDNS_STATE", "/var/lib/bnusparks-accelerator/ddns.json"))


def load_last_ip():
    try:
        return json.loads(state_path().read_text(encoding="utf-8")).get("ip", "")
    except (OSError, ValueError, AttributeError):
        return ""


def save_last_ip(ip):
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps({"ip": ip}), encoding="utf-8")
    temp.replace(path)


def client():
    secret_id = env("TENCENTCLOUD_SECRET_ID") or env("Tencent_SecretId")
    secret_key = env("TENCENTCLOUD_SECRET_KEY") or env("Tencent_SecretKey")
    if not secret_id or not secret_key:
        raise RuntimeError("缺少 TENCENTCLOUD_SECRET_ID / TENCENTCLOUD_SECRET_KEY")
    cred = credential.Credential(secret_id, secret_key)
    profile = ClientProfile()
    profile.httpProfile = HttpProfile()
    profile.httpProfile.endpoint = "dnspod.tencentcloudapi.com"
    return dnspod_client.DnspodClient(cred, "", profile)


def describe_records(cli, domain, subdomain, record_type="A"):
    request = models.DescribeRecordListRequest()
    request.Domain = domain
    request.SubDomain = subdomain
    request.RecordType = record_type
    response = cli.DescribeRecordList(request)
    records = response.RecordList or []
    return [r for r in records if r.Name == subdomain and r.Type == record_type]


def update_record(cli, domain, subdomain, ip, ttl, dry_run=False):
    records = describe_records(cli, domain, subdomain)
    record = records[0] if records else None
    if record and record.Value == ip:
        print(f"DNS already {subdomain}.{domain} -> {ip}")
        return False
    if dry_run:
        print(f"dry-run: {subdomain}.{domain} -> {ip} (record={record.RecordId if record else 'new'})")
        return True
    if record:
        request = models.ModifyRecordRequest()
        request.Domain = domain
        request.SubDomain = subdomain
        request.RecordId = record.RecordId
        request.RecordType = "A"
        request.RecordLine = env("DDNS_RECORD_LINE", "默认")
        request.Value = ip
        request.TTL = ttl
        cli.ModifyRecord(request)
        print(f"updated {subdomain}.{domain} -> {ip} (record={record.RecordId})")
    else:
        request = models.CreateRecordRequest()
        request.Domain = domain
        request.SubDomain = subdomain
        request.RecordType = "A"
        request.RecordLine = env("DDNS_RECORD_LINE", "默认")
        request.Value = ip
        request.TTL = ttl
        cli.CreateRecord(request)
        print(f"created {subdomain}.{domain} -> {ip}")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    domain = env("DDNS_DOMAIN", "jort.top")
    subdomain = env("DDNS_SUBDOMAIN", "bnu")
    interface = env("DDNS_INTERFACE", "eth0")
    ttl = int(env("DDNS_TTL", "600"))
    try:
        ip = local_ip(interface)
        if not args.force and not args.dry_run and ip == load_last_ip():
            print(f"local IP unchanged: {ip}")
            return 0
        changed = update_record(client(), domain, subdomain, ip, ttl, dry_run=args.dry_run)
        if changed and not args.dry_run:
            save_last_ip(ip)
        return 0
    except (TencentCloudSDKException, OSError, RuntimeError, ValueError) as exc:
        print(f"DDNS failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
