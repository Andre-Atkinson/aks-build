"""Optional: one demo hostname that follows the app from AKS to EKS, using a
plain Cloudflare DNS record - free on every Cloudflare plan.

This replaces the earlier Cloudflare Load Balancer setup (infra/cloudflare),
which was a $5/month add-on billed whether or not the demo was running. The
trade: no health checks flip the record automatically. Instead create.py points
it at AKS, and failover_demo.py points it at EKS once the restore there is
confirmed - which is also a cleaner story on camera, since visitors never land
on EKS before the app has actually been restored.

Configured entirely from .env; every function is a no-op if it isn't set:
  CLOUDFLARE_API_TOKEN  token with Zone > DNS > Edit on the zone
  CLOUDFLARE_ZONE_ID    the zone the hostname lives in
  DEMO_HOSTNAME         e.g. veeamon-tour.example.com
  CLOUDFLARE_PROXIED    optional, default true (orange cloud)
"""

from __future__ import annotations

import ipaddress
import os

import requests

API = "https://api.cloudflare.com/client/v4"
COMMENT = "aks-build Kasten DR demo - managed by orchestrator/demo_dns.py"
_ADDRESS_TYPES = ("A", "AAAA", "CNAME")


def configured() -> bool:
    return all(os.environ.get(k) for k in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ZONE_ID", "DEMO_HOSTNAME"))


def hostname() -> str:
    return os.environ["DEMO_HOSTNAME"]


def _call(method: str, path: str, **kwargs) -> dict:
    resp = requests.request(
        method,
        f"{API}/zones/{os.environ['CLOUDFLARE_ZONE_ID']}{path}",
        headers={"Authorization": f"Bearer {os.environ['CLOUDFLARE_API_TOKEN']}"},
        timeout=30,
        **kwargs,
    )
    body = resp.json()
    if not body.get("success"):
        raise RuntimeError(f"Cloudflare API {method} {path} failed: {body.get('errors')}")
    return body


def _existing_records() -> list[dict]:
    records = _call("GET", "/dns_records", params={"name": hostname(), "per_page": 100})["result"]
    return [r for r in records if r["type"] in _ADDRESS_TYPES]


def _record_type(target: str) -> str:
    try:
        return "AAAA" if ipaddress.ip_address(target).version == 6 else "A"
    except ValueError:
        return "CNAME"  # AWS load balancers hand out DNS names, not IPs


def point_at(target: str) -> None:
    """Make DEMO_HOSTNAME resolve to `target` - an IP (AKS) or a load
    balancer DNS name (EKS). Uses Cloudflare's batch endpoint so deleting the
    old record and creating the new one happen in one transaction: an A
    record can't be edited into a CNAME in place, and the two types can't
    coexist on one name.
    """
    proxied = os.environ.get("CLOUDFLARE_PROXIED", "true").lower() in ("1", "true", "yes")
    record = {
        "type": _record_type(target),
        "name": hostname(),
        "content": target,
        "proxied": proxied,
        "ttl": 1 if proxied else 60,  # 1 = automatic, required when proxied
        "comment": COMMENT,
    }
    existing = _existing_records()
    if len(existing) == 1 and all(existing[0].get(k) == record[k] for k in ("type", "content", "proxied")):
        return
    _call("POST", "/dns_records/batch", json={"deletes": [{"id": r["id"]} for r in existing], "posts": [record]})


def delete() -> None:
    existing = _existing_records()
    if existing:
        _call("POST", "/dns_records/batch", json={"deletes": [{"id": r["id"]} for r in existing]})
