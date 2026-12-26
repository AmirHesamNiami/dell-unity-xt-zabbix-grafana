#!/usr/bin/env python3
"""
Dell EMC Unity XT Enterprise Collector for Zabbix (7.0 LTS / 8.0+)
Optimized for Unity OE 5.x (including 5.5.x):
- Probes Historical Metrics (/api/types/metricValue/instances) cleanly WITHOUT per_page/interval bloat
- If Historical returns HTTP 500 (0x7d13001), immediately switches to chunked Real-Time Metrics
  (max 4 stat paths per query per Unity OE Error 0x7d1410d), running batches in parallel first (~7s total)
  with automatic sequential fallback, and always deleting every RT query in finally.
- Derives totalCallsRate, avgReadSize, avgWriteSize locally from raw rates to minimize API paths.
- Resilient 422 field-stripping for all hardware/inventory endpoints in slow & discovery modes.
"""

import argparse
import datetime
import email.utils
import json
import re
import subprocess
import sys
import time
from collections import defaultdict

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Raw paths confirmed valid on Unity OE 5.5 (13 total -> 4 batches of <=4)
LUN_RAW_PATHS = {
    "readsRate": "sp.*.storage.lun.*.readsRate",
    "writesRate": "sp.*.storage.lun.*.writesRate",
    "responseTime": "sp.*.storage.lun.*.responseTime",
    "queueLength": "sp.*.storage.lun.*.queueLength",
    "readBytesRate": "sp.*.storage.lun.*.readBytesRate",
    "writeBytesRate": "sp.*.storage.lun.*.writeBytesRate",
}

SP_RAW_PATHS = {
    "cpuUtilization": "sp.*.cpu.summary.utilization",
    "dirtyBytes": "sp.*.blockCache.global.summary.dirtyBytes",
}

FCPORT_RAW_PATHS = {
    "readsRate": "sp.*.fibreChannel.fePort.*.readsRate",
    "writesRate": "sp.*.fibreChannel.fePort.*.writesRate",
    "readBytesRate": "sp.*.fibreChannel.fePort.*.readBytesRate",
    "writeBytesRate": "sp.*.fibreChannel.fePort.*.writeBytesRate",
}

DISK_RAW_PATHS = {
    "responseTime": "sp.*.physical.disk.*.responseTime",
}

HW_SIMPLE_TYPES = [
    ("powerSupply", "psu", "id,name,health,needsReplacement,firmwareVersion"),
    ("fan", "fan", "id,name,health,needsReplacement"),
    ("battery", "bbu", "id,name,health,needsReplacement,firmwareVersion"),
    ("memoryModule", "mem", "id,name,health,needsReplacement"),
    ("ioModule", "iomodule", "id,name,health,needsReplacement"),
    ("lcc", "lcc", "id,name,health,needsReplacement"),
    ("ssc", "ssc", "id,name,health,needsReplacement"),
]


class UnityClient:
    def __init__(self, ip: str, port: int, user: str, password: str, timeout: int = 20, debug: bool = False):
        self.base_url = f"https://{ip}:{port}/api"
        self.debug = debug
        self.timeout = timeout
        self.csrf_token = None
        self.unity_now_utc = None
        self.session = requests.Session()
        self.session.auth = (user, password)
        self.session.verify = False
        self.session.headers.update({
            "X-EMC-REST-CLIENT": "true",
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    def _raise_with_body(self, resp: requests.Response):
        if resp.status_code >= 400:
            body_preview = resp.text[:500].replace("\n", " ")
            raise requests.HTTPError(
                f"{resp.status_code} {resp.reason} for url: {resp.url} | body: {body_preview}",
                response=resp,
            )

    def login(self):
        url = f"{self.base_url}/types/loginSessionInfo/instances"
        r = self.session.get(url, timeout=self.timeout)
        self._raise_with_body(r)
        self.csrf_token = r.headers.get("EMC-CSRF-TOKEN")
        if self.csrf_token:
            self.session.headers.update({"EMC-CSRF-TOKEN": self.csrf_token})
        date_hdr = r.headers.get("Date")
        if date_hdr:
            try:
                self.unity_now_utc = email.utils.parsedate_to_datetime(date_hdr).astimezone(datetime.timezone.utc)
            except Exception:
                self.unity_now_utc = None
        if self.debug:
            print(f"[DEBUG] Logged in successfully. CSRF present: {bool(self.csrf_token)} UnityUTC={self.unity_now_utc}", file=sys.stderr)

    def logout(self):
        try:
            url = f"{self.base_url}/types/loginSessionInfo/action/logout"
            self.session.post(url, json={"localCleanupOnly": True}, timeout=10)
            if self.debug:
                print("[DEBUG] Logged out cleanly.", file=sys.stderr)
        except Exception as exc:
            if self.debug:
                print(f"[DEBUG] Logout warning (ignored): {exc}", file=sys.stderr)

    def get_instances(self, resource_type: str, fields: str = None, flt: str = None, paginate: bool = True) -> list:
        entries = []
        page = 1
        while True:
            params = {}
            if paginate:
                params["per_page"] = 2000
                params["page"] = page
            if fields:
                params["fields"] = fields
            if flt:
                params["filter"] = flt
            url = f"{self.base_url}/types/{resource_type}/instances"
            r = self.session.get(url, params=params, timeout=self.timeout)
            self._raise_with_body(r)
            data = r.json()
            batch = data.get("entries", [])
            entries.extend(batch)
            if not paginate or len(batch) < 2000:
                break
            page += 1
        return [e.get("content", {}) for e in entries]

    def get_instances_safe(self, resource_type: str, fields: str = None, flt: str = None, paginate: bool = True) -> list:
        field_list = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
        for _ in range(8):
            cur_fields = ",".join(field_list) if field_list else None
            try:
                return self.get_instances(resource_type, fields=cur_fields, flt=flt, paginate=paginate)
            except requests.HTTPError as exc:
                resp = exc.response
                if resp is not None and resp.status_code == 422 and field_list:
                    body = resp.text
                    m = re.search(r"\[([A-Za-z0-9_.]+)\]|'([A-Za-z0-9_.]+)'|\"([A-Za-z0-9_.]+)\" is not", body)
                    bad_field = None
                    if m:
                        bad_field = next((g for g in m.groups() if g), None)
                        if bad_field and "." in bad_field:
                            bad_field = bad_field.split(".")[-1]
                    if bad_field and bad_field in field_list:
                        if self.debug:
                            print(f"[DEBUG] {resource_type}: stripping unsupported field '{bad_field}' and retrying", file=sys.stderr)
                        field_list.remove(bad_field)
                        continue
                    minimal = [f for f in ("id", "name", "health") if f in field_list]
                    if minimal and minimal != field_list:
                        if self.debug:
                            print(f"[DEBUG] {resource_type}: 422 fallback to minimal fields {minimal}", file=sys.stderr)
                        field_list = minimal
                        continue
                if self.debug:
                    print(f"[DEBUG] {resource_type} skipped due to error: {exc}", file=sys.stderr)
                return []
            except Exception as exc:
                if self.debug:
                    print(f"[DEBUG] {resource_type} skipped due to exception: {exc}", file=sys.stderr)
                return []
        return []

    def try_historical_metric(self, path: str, lookback_minutes: int = 15):
        """
        Clean official Unity REST API historical metricValue query (NO per_page, NO interval in fields).
        Returns (ok: bool, values: dict).
        """
        now_utc = self.unity_now_utc or datetime.datetime.now(datetime.timezone.utc)
        since = (now_utc - datetime.timedelta(minutes=lookback_minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        url = f"{self.base_url}/types/metricValue/instances"

        candidates = [
            {"fields": "path,timestamp,values", "filter": f'path eq "{path}" and timestamp ge "{since}"'},
            {"fields": "path,timestamp,values", "filter": f'path eq "{path}"'},
            {"filter": f'path eq "{path}"'},
        ]
        for params in candidates:
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
                self._raise_with_body(r)
                rows = [e.get("content", {}) for e in r.json().get("entries", [])]
                if rows:
                    rows.sort(key=lambda x: x.get("timestamp", ""))
                    latest = rows[-1]
                    if self.debug:
                        print(f"[DEBUG] Hist OK {path} ts={latest.get('timestamp')} keys={len(latest.get('values', {}))}", file=sys.stderr)
                    return True, latest.get("values", {})
                # HTTP 200 but empty entries -> try next wider candidate
            except Exception as exc:
                if self.debug:
                    print(f"[DEBUG] Hist probe failed for {path} ({params}): {exc}", file=sys.stderr)
                continue
        return False, {}

    def _create_rt_query(self, paths: list, rt_interval: int):
        r = self.session.post(
            f"{self.base_url}/types/metricRealTimeQuery/instances",
            json={"paths": paths, "interval": rt_interval},
            timeout=self.timeout,
        )
        self._raise_with_body(r)
        return r.json().get("content", {}).get("id")

    def _read_rt_query(self, qid) -> dict:
        out = {}
        r = self.session.get(
            f"{self.base_url}/types/metricQueryResult/instances",
            params={"filter": f"queryId eq {qid}", "fields": "path,values,timestamp"},
            timeout=self.timeout,
        )
        self._raise_with_body(r)
        for e in r.json().get("entries", []):
            c = e.get("content", {})
            p = c.get("path")
            if p and isinstance(c.get("values"), dict):
                out[p] = c["values"]
        return out

    def _delete_rt_query(self, qid):
        try:
            self.session.delete(f"{self.base_url}/instances/metricRealTimeQuery/{qid}", timeout=10)
            if self.debug:
                print(f"[DEBUG] Deleted RT query id={qid}", file=sys.stderr)
        except Exception as exc:
            if self.debug:
                print(f"[DEBUG] Delete RT query id={qid} warning: {exc}", file=sys.stderr)

    def fetch_metrics_realtime_chunked(self, paths: list, max_per_query: int = 4, rt_interval: int = 5) -> dict:
        """
        Collects Real-Time metrics respecting Unity's strict 4-path-per-query limit (Error 0x7d1410d).
        Tries creating all 4-path chunks simultaneously (1 single 6s sleep -> ~7s total).
        If Unity limits concurrent queries, cleanly falls back to sequential 4-path chunks.
        Always deletes every created RT query in finally.
        """
        chunks = [paths[i:i + max_per_query] for i in range(0, len(paths), max_per_query)]
        results = {}
        created_qids = []
        remaining_chunks = []

        # Phase 1: Try creating all chunks concurrently so we only sleep ONCE
        try:
            for idx, chunk in enumerate(chunks):
                try:
                    qid = self._create_rt_query(chunk, rt_interval)
                    if qid is not None:
                        created_qids.append(qid)
                        if self.debug:
                            print(f"[DEBUG] Created RT query id={qid} (batch {idx + 1}/{len(chunks)}, {len(chunk)} paths)", file=sys.stderr)
                except Exception as exc:
                    if self.debug:
                        print(f"[DEBUG] Concurrent RT batch {idx + 1} deferred ({exc}); will run sequentially", file=sys.stderr)
                    remaining_chunks.append(chunk)

            if created_qids:
                wait_s = rt_interval + 1
                if self.debug:
                    print(f"[DEBUG] Waiting {wait_s}s for {len(created_qids)} concurrent RT query(ies)...", file=sys.stderr)
                time.sleep(wait_s)
                for qid in created_qids:
                    try:
                        res = self._read_rt_query(qid)
                        results.update(res)
                        if self.debug:
                            print(f"[DEBUG] RT query id={qid} returned {len(res)} paths", file=sys.stderr)
                    except Exception as exc:
                        if self.debug:
                            print(f"[DEBUG] Read RT query id={qid} failed: {exc}", file=sys.stderr)
        finally:
            for qid in created_qids:
                self._delete_rt_query(qid)

        # Phase 2: Sequential fallback for any chunks deferred due to concurrent limit
        for idx, chunk in enumerate(remaining_chunks):
            qid = None
            try:
                qid = self._create_rt_query(chunk, rt_interval)
                if qid is not None:
                    if self.debug:
                        print(f"[DEBUG] Sequential RT query id={qid} ({len(chunk)} paths); waiting {rt_interval + 1}s...", file=sys.stderr)
                    time.sleep(rt_interval + 1)
                    res = self._read_rt_query(qid)
                    results.update(res)
                    if self.debug:
                        print(f"[DEBUG] Sequential RT query id={qid} returned {len(res)} paths", file=sys.stderr)
            except Exception as exc:
                if self.debug:
                    print(f"[DEBUG] Sequential RT batch {idx + 1} failed: {exc}", file=sys.stderr)
            finally:
                if qid is not None:
                    self._delete_rt_query(qid)

        return results

    def fetch_all_perf_metrics(self, all_paths: list, rt_interval: int = 5) -> dict:
        """
        Probes Historical API once on SP CPU. If Historical works, fetches all paths via Historical (~1.5s).
        If Historical returns HTTP 500 (e.g. Unity 0x7d13001), skips wasting time and immediately uses
        chunked Real-Time queries (4 paths/query).
        """
        probe_path = "sp.*.cpu.summary.utilization"
        hist_ok, probe_vals = self.try_historical_metric(probe_path)
        if hist_ok:
            if self.debug:
                print("[DEBUG] Historical metricValue works! Fetching remaining paths via Historical API...", file=sys.stderr)
            results = {probe_path: probe_vals}
            for p in all_paths:
                if p == probe_path:
                    continue
                ok, vals = self.try_historical_metric(p)
                if ok:
                    results[p] = vals
            return results

        if self.debug:
            print("[DEBUG] Historical metricValue unavailable (HTTP 500); switching immediately to 4-path chunked Real-Time API...", file=sys.stderr)
        return self.fetch_metrics_realtime_chunked(all_paths, max_per_query=4, rt_interval=rt_interval)


def safe_float(val, default=0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def safe_int(val, default=0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def extract_link_up(obj: dict) -> int:
    if "isLinkUp" in obj and obj["isLinkUp"] is not None:
        return 1 if obj["isLinkUp"] else 0
    op = obj.get("operationalStatus", [])
    if isinstance(op, list):
        if 10 in op:
            return 1
        if 11 in op:
            return 0
        if 2 in op:
            return 1
    if "currentSpeed" in obj and obj["currentSpeed"] is not None:
        spd = safe_int(obj["currentSpeed"], 0)
        if spd > 0:
            return 1
    return 0


def parse_eol_days(eol_str: str) -> int:
    if not eol_str or not isinstance(eol_str, str):
        return 99999
    try:
        cleaned = eol_str.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        return int((dt - now).total_seconds() // 86400)
    except Exception:
        return 99999


def zbx_line(host: str, key: str, value) -> str:
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")
        return f'"{host}" {key} "{escaped}"'
    return f'"{host}" {key} {value}'


def send_to_zabbix(zbx_server: str, zbx_port: int, lines: list, debug: bool = False) -> int:
    if not lines:
        return 0
    payload = "\n".join(lines) + "\n"
    if debug:
        print(f"[DEBUG] Sending {len(lines)} items to {zbx_server}:{zbx_port}", file=sys.stderr)
        for sample in lines[:15]:
            print(f"  {sample}", file=sys.stderr)
    cmd = ["zabbix_sender", "-z", zbx_server, "-p", str(zbx_port), "-i", "-"]
    proc = subprocess.run(cmd, input=payload, text=True, capture_output=True)
    if debug:
        print(f"[DEBUG] zabbix_sender rc={proc.returncode} stdout={proc.stdout.strip()} stderr={proc.stderr.strip()}", file=sys.stderr)
    return 0 if proc.returncode in (0, 2) else proc.returncode


def push_lld(lines: list, host: str, key: str, items: list):
    payload = json.dumps({"data": items}, separators=(",", ":"))
    lines.append(zbx_line(host, key, payload))


def run_discovery(client: UnityClient, host: str, zbx_server: str, zbx_port: int, debug: bool) -> int:
    lines = []

    pools = client.get_instances_safe("pool", fields="id,name")
    pool_name_map = {p["id"]: p.get("name", p["id"]) for p in pools if "id" in p}
    push_lld(lines, host, "unity.pool.perf.discovery", [
        {"{#ID}": p["id"], "{#NAME}": p.get("name", p["id"])} for p in pools if "id" in p
    ])

    luns = client.get_instances_safe("lun", fields="id,name,wwn,isThinEnabled,pool")
    push_lld(lines, host, "unity.lun.perf.discovery", [
        {
            "{#ID}": l["id"],
            "{#NAME}": l.get("name", l["id"]),
            "{#THIN}": "1" if l.get("isThinEnabled") else "0",
            "{#PROV}": "Thin" if l.get("isThinEnabled") else "Thick",
            "{#POOL}": pool_name_map.get(l.get("pool", {}).get("id", ""), "Unknown"),
            "{#WWN}": l.get("wwn", ""),
        }
        for l in luns if "id" in l
    ])

    sps = client.get_instances_safe("storageProcessor", fields="id,name")
    push_lld(lines, host, "unity.sp.perf.discovery", [
        {"{#ID}": sp["id"].lower(), "{#NAME}": sp.get("name", sp["id"])} for sp in sps if "id" in sp
    ])

    fc_ports = client.get_instances_safe("fcPort", fields="id,name,storageProcessor")
    push_lld(lines, host, "unity.fcport.perf.discovery", [
        {
            "{#ID}": fp["id"],
            "{#NAME}": fp.get("name", fp["id"]),
            "{#SP}": fp.get("storageProcessor", {}).get("id", "").lower(),
        }
        for fp in fc_ports if "id" in fp
    ])

    eth_ports = client.get_instances_safe("ethernetPort", fields="id,name,storageProcessor")
    push_lld(lines, host, "unity.ethport.discovery", [
        {
            "{#ID}": ep["id"],
            "{#NAME}": ep.get("name", ep["id"]),
            "{#SP}": ep.get("storageProcessor", {}).get("id", "").lower(),
        }
        for ep in eth_ports if "id" in ep
    ])

    sas_ports = client.get_instances_safe("sasPort", fields="id,name,storageProcessor")
    push_lld(lines, host, "unity.sasport.discovery", [
        {
            "{#ID}": sp["id"],
            "{#NAME}": sp.get("name", sp["id"]),
            "{#SP}": sp.get("storageProcessor", {}).get("id", "").lower(),
        }
        for sp in sas_ports if "id" in sp
    ])

    disks = client.get_instances_safe("disk", fields="id,name")
    push_lld(lines, host, "unity.disk.perf.discovery", [
        {"{#ID}": d["id"], "{#NAME}": d.get("name", d["id"])} for d in disks if "id" in d
    ])

    dpes = client.get_instances_safe("dpe", fields="id,name")
    push_lld(lines, host, "unity.dpe.discovery", [
        {"{#ID}": e["id"], "{#NAME}": e.get("name", e["id"])} for e in dpes if "id" in e
    ])
    daes = client.get_instances_safe("dae", fields="id,name")
    push_lld(lines, host, "unity.dae.discovery", [
        {"{#ID}": e["id"], "{#NAME}": e.get("name", e["id"])} for e in daes if "id" in e
    ])

    for api_type, short_name, _ in HW_SIMPLE_TYPES:
        objs = client.get_instances_safe(api_type, fields="id,name")
        push_lld(lines, host, f"unity.{short_name}.discovery", [
            {"{#ID}": o["id"], "{#NAME}": o.get("name", o["id"])} for o in objs if "id" in o
        ])

    hosts_list = client.get_instances_safe("host", fields="id,name,type")
    push_lld(lines, host, "unity.host.discovery", [
        {"{#ID}": h["id"], "{#NAME}": h.get("name", h["id"])} for h in hosts_list if "id" in h
    ])

    reps = client.get_instances_safe("replicationSession", fields="id,name")
    push_lld(lines, host, "unity.replication.discovery", [
        {"{#ID}": r["id"], "{#NAME}": r.get("name", r["id"])} for r in reps if "id" in r
    ])

    nas_list = client.get_instances_safe("nasServer", fields="id,name")
    push_lld(lines, host, "unity.nasserver.discovery", [
        {"{#ID}": n["id"], "{#NAME}": n.get("name", n["id"])} for n in nas_list if "id" in n
    ])
    fs_list = client.get_instances_safe("filesystem", fields="id,name")
    push_lld(lines, host, "unity.filesystem.discovery", [
        {"{#ID}": f["id"], "{#NAME}": f.get("name", f["id"])} for f in fs_list if "id" in f
    ])
    cifs_list = client.get_instances_safe("cifsServer", fields="id,name")
    push_lld(lines, host, "unity.cifsserver.discovery", [
        {"{#ID}": c["id"], "{#NAME}": c.get("name", c["id"])} for c in cifs_list if "id" in c
    ])

    return send_to_zabbix(zbx_server, zbx_port, lines, debug=debug)


def run_fast(client: UnityClient, host: str, zbx_server: str, zbx_port: int, rt_interval: int, debug: bool) -> int:
    lines = []

    # --- A. Active Unisphere Alerts ---
    alerts = client.get_instances_safe("alert", fields="id,severity,state,isAcknowledged,message,timestamp")
    cnt_crit = cnt_err = cnt_warn = cnt_active = 0
    latest_crit_msg = "No active critical/error alerts"
    active_high_msgs = []
    for a in alerts:
        if a.get("state", 0) != 0 or a.get("isAcknowledged") is True:
            continue
        cnt_active += 1
        sev = a.get("severity", 6)
        if sev in (0, 1, 2):
            cnt_crit += 1
            active_high_msgs.append((a.get("timestamp", ""), f"[CRIT] {a.get('message', '')}"))
        elif sev == 3:
            cnt_err += 1
            active_high_msgs.append((a.get("timestamp", ""), f"[ERR] {a.get('message', '')}"))
        elif sev == 4:
            cnt_warn += 1
    if active_high_msgs:
        active_high_msgs.sort(key=lambda x: x[0])
        latest_crit_msg = active_high_msgs[-1][1][:240]

    lines.append(zbx_line(host, "unity.alerts.active.total", cnt_active))
    lines.append(zbx_line(host, "unity.alerts.active.critical", cnt_crit))
    lines.append(zbx_line(host, "unity.alerts.active.error", cnt_err))
    lines.append(zbx_line(host, "unity.alerts.active.warning", cnt_warn))
    lines.append(zbx_line(host, "unity.alerts.latest.message", latest_crit_msg))

    # --- B. LUN Config, Capacity, Provisioning, Snapshots & Trespass ---
    lun_fields = "id,name,health,isThinEnabled,sizeTotal,sizeAllocated,snapsSizeAllocated,snapCount,currentNode,defaultNode"
    luns = client.get_instances_safe("lun", fields=lun_fields)
    lun_ids = {l["id"]: l for l in luns if "id" in l}

    cnt_thin = cnt_thick = cnt_trespassed = 0
    for lid, l in lun_ids.items():
        is_thin = 1 if l.get("isThinEnabled") else 0
        cnt_thin += is_thin
        cnt_thick += (1 - is_thin)
        cur_node = l.get("currentNode")
        def_node = l.get("defaultNode")
        trespassed = 1 if (cur_node is not None and def_node is not None and cur_node != def_node) else 0
        cnt_trespassed += trespassed

        lines.append(zbx_line(host, f"unity.lun.health[{lid}]", safe_int(l.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, f"unity.lun.isThin[{lid}]", is_thin))
        lines.append(zbx_line(host, f"unity.lun.trespassed[{lid}]", trespassed))
        lines.append(zbx_line(host, f"unity.lun.sizeTotal[{lid}]", safe_int(l.get("sizeTotal", 0))))
        lines.append(zbx_line(host, f"unity.lun.sizeAllocated[{lid}]", safe_int(l.get("sizeAllocated", 0))))
        lines.append(zbx_line(host, f"unity.lun.snapAllocated[{lid}]", safe_int(l.get("snapsSizeAllocated", 0))))
        lines.append(zbx_line(host, f"unity.lun.snapCount[{lid}]", safe_int(l.get("snapCount", 0))))

    lines.append(zbx_line(host, "unity.array.luns.total", len(lun_ids)))
    lines.append(zbx_line(host, "unity.array.luns.thin", cnt_thin))
    lines.append(zbx_line(host, "unity.array.luns.thick", cnt_thick))
    lines.append(zbx_line(host, "unity.array.luns.trespassed", cnt_trespassed))

    # --- C. Fetch ALL 13 Raw Performance Metrics (Historical -> 4-Path Chunked Real-Time Fallback) ---
    ordered_paths = (
        list(LUN_RAW_PATHS.values())
        + list(SP_RAW_PATHS.values())
        + list(FCPORT_RAW_PATHS.values())
        + list(DISK_RAW_PATHS.values())
    )
    perf_data = client.fetch_all_perf_metrics(ordered_paths, rt_interval=rt_interval)

    # Parse LUN per-SP metrics
    def extract_lun_sp(path: str) -> dict:
        out = defaultdict(dict)
        vals = perf_data.get(path, {})
        for sp_name, obj_map in vals.items():
            if isinstance(obj_map, dict):
                for lid, val in obj_map.items():
                    if lid in lun_ids:
                        out[lid][sp_name] = safe_float(val)
        return out

    lun_reads_sp = extract_lun_sp(LUN_RAW_PATHS["readsRate"])
    lun_writes_sp = extract_lun_sp(LUN_RAW_PATHS["writesRate"])
    lun_rbps_sp = extract_lun_sp(LUN_RAW_PATHS["readBytesRate"])
    lun_wbps_sp = extract_lun_sp(LUN_RAW_PATHS["writeBytesRate"])
    lun_lat_sp = extract_lun_sp(LUN_RAW_PATHS["responseTime"])
    lun_queue_sp = extract_lun_sp(LUN_RAW_PATHS["queueLength"])

    arr_read_iops = arr_write_iops = arr_total_iops = 0.0
    arr_read_bps = arr_write_bps = 0.0
    arr_lat_weighted_num = arr_lat_weighted_den = arr_lat_max = 0.0

    for lid in lun_ids:
        r_iops = round(sum(lun_reads_sp.get(lid, {}).values()), 3)
        w_iops = round(sum(lun_writes_sp.get(lid, {}).values()), 3)
        t_iops = round(r_iops + w_iops, 3)
        r_bps = round(sum(lun_rbps_sp.get(lid, {}).values()), 2)
        w_bps = round(sum(lun_wbps_sp.get(lid, {}).values()), 2)
        q_len = round(sum(lun_queue_sp.get(lid, {}).values()), 3)
        avg_r_sz = round(r_bps / r_iops, 2) if r_iops > 0 else 0.0
        avg_w_sz = round(w_bps / w_iops, 2) if w_iops > 0 else 0.0

        # IOPS-weighted response time across SPA/SPB (microseconds -> milliseconds)
        lat_map = lun_lat_sp.get(lid, {})
        if not lat_map:
            lat_ms = 0.0
        else:
            num = den = 0.0
            for sp_name, lat_us in lat_map.items():
                sp_w = lun_reads_sp.get(lid, {}).get(sp_name, 0.0) + lun_writes_sp.get(lid, {}).get(sp_name, 0.0)
                if sp_w > 0:
                    num += lat_us * sp_w
                    den += sp_w
            lat_us_final = (num / den) if den > 0 else max(lat_map.values())
            lat_ms = round(lat_us_final / 1000.0, 3)

        lines.append(zbx_line(host, f"unity.lun.readsRate[{lid}]", r_iops))
        lines.append(zbx_line(host, f"unity.lun.writesRate[{lid}]", w_iops))
        lines.append(zbx_line(host, f"unity.lun.totalCallsRate[{lid}]", t_iops))
        lines.append(zbx_line(host, f"unity.lun.readBytesRate[{lid}]", r_bps))
        lines.append(zbx_line(host, f"unity.lun.writeBytesRate[{lid}]", w_bps))
        lines.append(zbx_line(host, f"unity.lun.responseTime[{lid}]", lat_ms))
        lines.append(zbx_line(host, f"unity.lun.queueLength[{lid}]", q_len))
        lines.append(zbx_line(host, f"unity.lun.avgReadSize[{lid}]", avg_r_sz))
        lines.append(zbx_line(host, f"unity.lun.avgWriteSize[{lid}]", avg_w_sz))

        arr_read_iops += r_iops
        arr_write_iops += w_iops
        arr_total_iops += t_iops
        arr_read_bps += r_bps
        arr_write_bps += w_bps
        if t_iops > 0:
            arr_lat_weighted_num += lat_ms * t_iops
            arr_lat_weighted_den += t_iops
        if lat_ms > arr_lat_max:
            arr_lat_max = lat_ms

    arr_lat_avg = round(arr_lat_weighted_num / arr_lat_weighted_den, 3) if arr_lat_weighted_den > 0 else 0.0
    lines.append(zbx_line(host, "unity.array.iops.read", round(arr_read_iops, 3)))
    lines.append(zbx_line(host, "unity.array.iops.write", round(arr_write_iops, 3)))
    lines.append(zbx_line(host, "unity.array.iops.total", round(arr_total_iops, 3)))
    lines.append(zbx_line(host, "unity.array.throughput.read", round(arr_read_bps, 2)))
    lines.append(zbx_line(host, "unity.array.throughput.write", round(arr_write_bps, 2)))
    lines.append(zbx_line(host, "unity.array.throughput.total", round(arr_read_bps + arr_write_bps, 2)))
    lines.append(zbx_line(host, "unity.array.latency.avg", arr_lat_avg))
    lines.append(zbx_line(host, "unity.array.latency.max", round(arr_lat_max, 3)))

    # --- D. Pool Capacity, Snapshots & Data Reduction ---
    pools = client.get_instances_safe(
        "pool",
        fields="id,sizeTotal,sizeUsed,sizeFree,sizeSubscribed,snapSizeUsed,health,dataReductionRatio,dataReductionPercent,dataReductionSizeSaved"
    )
    for p in pools:
        pid = p.get("id")
        if not pid:
            continue
        lines.append(zbx_line(host, f"unity.pool.health[{pid}]", safe_int(p.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, f"unity.pool.sizeTotal[{pid}]", safe_int(p.get("sizeTotal", 0))))
        lines.append(zbx_line(host, f"unity.pool.sizeUsed[{pid}]", safe_int(p.get("sizeUsed", 0))))
        lines.append(zbx_line(host, f"unity.pool.sizeFree[{pid}]", safe_int(p.get("sizeFree", 0))))
        lines.append(zbx_line(host, f"unity.pool.sizeSubscribed[{pid}]", safe_int(p.get("sizeSubscribed", 0))))
        lines.append(zbx_line(host, f"unity.pool.snapSizeUsed[{pid}]", safe_int(p.get("snapSizeUsed", 0))))
        if "dataReductionRatio" in p:
            lines.append(zbx_line(host, f"unity.pool.drRatio[{pid}]", round(safe_float(p.get("dataReductionRatio", 1.0)), 2)))
        if "dataReductionPercent" in p:
            lines.append(zbx_line(host, f"unity.pool.drPercent[{pid}]", round(safe_float(p.get("dataReductionPercent", 0.0)), 2)))
        if "dataReductionSizeSaved" in p:
            lines.append(zbx_line(host, f"unity.pool.drSaved[{pid}]", safe_int(p.get("dataReductionSizeSaved", 0))))

    # --- E. Storage Processor CPU & Dirty Cache ---
    for m_key, m_path in SP_RAW_PATHS.items():
        vals = perf_data.get(m_path, {})
        for sp_name, val in vals.items():
            lines.append(zbx_line(host, f"unity.sp.{m_key}[{sp_name.lower()}]", round(safe_float(val), 3)))

    # --- F. FC Front-End Ports Performance ---
    fc_ports = client.get_instances_safe("fcPort", fields="id")
    fc_ids = [fp["id"] for fp in fc_ports if "id" in fp]
    if fc_ids:
        for m_key, m_path in FCPORT_RAW_PATHS.items():
            vals_by_sp = perf_data.get(m_path, {})
            port_vals = {}
            for sp_name, obj_map in vals_by_sp.items():
                if isinstance(obj_map, dict):
                    for fid, val in obj_map.items():
                        port_vals[fid] = port_vals.get(fid, 0.0) + safe_float(val)
            for fid in fc_ids:
                lines.append(zbx_line(host, f"unity.fcport.{m_key}[{fid}]", round(port_vals.get(fid, 0.0), 3)))

    # --- G. Physical Disks Latency (ms) ---
    disks = client.get_instances_safe("disk", fields="id")
    disk_ids = [d["id"] for d in disks if "id" in d]
    disk_lat_by_sp = perf_data.get(DISK_RAW_PATHS["responseTime"], {})
    disk_vals = defaultdict(list)
    for sp_name, obj_map in disk_lat_by_sp.items():
        if isinstance(obj_map, dict):
            for did, val in obj_map.items():
                disk_vals[did].append(safe_float(val))
    for did in disk_ids:
        v_list = disk_vals.get(did, [])
        lat_ms = round(max(v_list) / 1000.0, 3) if v_list else 0.0
        lines.append(zbx_line(host, f"unity.disk.responseTime[{did}]", lat_ms))

    return send_to_zabbix(zbx_server, zbx_port, lines, debug=debug)


def run_slow(client: UnityClient, host: str, zbx_server: str, zbx_port: int, debug: bool) -> int:
    lines = []

    bsi = client.get_instances_safe("basicSystemInfo", fields="model,name,softwareVersion,softwareFullVersion,apiVersion")
    if bsi:
        b = bsi[0]
        lines.append(zbx_line(host, "unity.system.model", str(b.get("model", ""))))
        lines.append(zbx_line(host, "unity.system.softwareVersion", str(b.get("softwareFullVersion") or b.get("softwareVersion", ""))))

    sys_info = client.get_instances_safe("system", fields="health,serialNumber,currentPower,avgPower")
    if sys_info:
        s0 = sys_info[0]
        lines.append(zbx_line(host, "unity.system.health", safe_int(s0.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, "unity.system.serialNumber", str(s0.get("serialNumber", ""))))
        if "currentPower" in s0:
            lines.append(zbx_line(host, "unity.system.currentPower", safe_int(s0.get("currentPower", 0))))
        if "avgPower" in s0:
            lines.append(zbx_line(host, "unity.system.avgPower", safe_int(s0.get("avgPower", 0))))

    syscap = client.get_instances_safe(
        "systemCapacity",
        fields="sizeTotal,sizeUsed,sizeFree,sizeSubscribed,dataReductionRatio,dataReductionPercent,dataReductionSizeSaved,overallEfficiencyRatio,thinSavingsRatio,totalLogicalSize"
    )
    if syscap:
        c0 = syscap[0]
        for k in ("sizeTotal", "sizeUsed", "sizeFree", "sizeSubscribed", "dataReductionSizeSaved", "totalLogicalSize"):
            if k in c0:
                lines.append(zbx_line(host, f"unity.syscap.{k}", safe_int(c0.get(k, 0))))
        for k in ("dataReductionRatio", "dataReductionPercent", "overallEfficiencyRatio", "thinSavingsRatio"):
            if k in c0:
                lines.append(zbx_line(host, f"unity.syscap.{k}", round(safe_float(c0.get(k, 0.0)), 2)))

    fc_cache = client.get_instances_safe("fastCache", fields="id,health")
    if fc_cache:
        lines.append(zbx_line(host, "unity.fastcache.health", safe_int(fc_cache[0].get("health", {}).get("value", 5))))
    else:
        lines.append(zbx_line(host, "unity.fastcache.health", 5))

    sps = client.get_instances_safe("storageProcessor", fields="id,health,needsReplacement,biosFirmwareRevision,emcSerialNumber")
    for sp in sps:
        sid = sp.get("id", "").lower()
        if not sid:
            continue
        lines.append(zbx_line(host, f"unity.sp.health[{sid}]", safe_int(sp.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, f"unity.sp.needsReplacement[{sid}]", 1 if sp.get("needsReplacement") else 0))
        if "biosFirmwareRevision" in sp:
            lines.append(zbx_line(host, f"unity.sp.bios[{sid}]", str(sp.get("biosFirmwareRevision", ""))))
        if "emcSerialNumber" in sp:
            lines.append(zbx_line(host, f"unity.sp.serial[{sid}]", str(sp.get("emcSerialNumber", ""))))

    for enc_type in ("dpe", "dae"):
        encs = client.get_instances_safe(enc_type, fields="id,health,needsReplacement,currentPower,currentTemperature")
        for e in encs:
            eid = e.get("id")
            if not eid:
                continue
            lines.append(zbx_line(host, f"unity.{enc_type}.health[{eid}]", safe_int(e.get("health", {}).get("value", 0))))
            lines.append(zbx_line(host, f"unity.{enc_type}.needsReplacement[{eid}]", 1 if e.get("needsReplacement") else 0))
            if "currentPower" in e:
                lines.append(zbx_line(host, f"unity.{enc_type}.currentPower[{eid}]", safe_int(e.get("currentPower", 0))))
            if "currentTemperature" in e and e["currentTemperature"] is not None:
                lines.append(zbx_line(host, f"unity.{enc_type}.temperature[{eid}]", round(safe_float(e["currentTemperature"]), 1)))

    for api_type, short_name, fields in HW_SIMPLE_TYPES:
        objs = client.get_instances_safe(api_type, fields=fields)
        for o in objs:
            oid = o.get("id")
            if not oid:
                continue
            lines.append(zbx_line(host, f"unity.{short_name}.health[{oid}]", safe_int(o.get("health", {}).get("value", 0))))
            lines.append(zbx_line(host, f"unity.{short_name}.needsReplacement[{oid}]", 1 if o.get("needsReplacement") else 0))

    disks = client.get_instances_safe("disk", fields="id,health,needsReplacement,estimatedEOL,emcSerialNumber")
    for d in disks:
        did = d.get("id")
        if not did:
            continue
        lines.append(zbx_line(host, f"unity.disk.health[{did}]", safe_int(d.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, f"unity.disk.needsReplacement[{did}]", 1 if d.get("needsReplacement") else 0))
        lines.append(zbx_line(host, f"unity.disk.eolDays[{did}]", parse_eol_days(d.get("estimatedEOL"))))
        if "emcSerialNumber" in d:
            lines.append(zbx_line(host, f"unity.disk.serial[{did}]", str(d.get("emcSerialNumber", ""))))

    for api_type, short_name, fields in [
        ("fcPort", "fcport", "id,health,needsReplacement,currentSpeed"),
        ("ethernetPort", "ethport", "id,health,needsReplacement,isLinkUp,speed"),
        ("sasPort", "sasport", "id,health,needsReplacement,currentSpeed"),
    ]:
        ports = client.get_instances_safe(api_type, fields=fields)
        for p in ports:
            pid = p.get("id")
            if not pid:
                continue
            lines.append(zbx_line(host, f"unity.{short_name}.health[{pid}]", safe_int(p.get("health", {}).get("value", 0))))
            lines.append(zbx_line(host, f"unity.{short_name}.needsReplacement[{pid}]", 1 if p.get("needsReplacement") else 0))
            lines.append(zbx_line(host, f"unity.{short_name}.linkUp[{pid}]", extract_link_up(p)))

    hosts_list = client.get_instances_safe("host", fields="id,name,health")
    initiators = client.get_instances_safe("hostInitiator", fields="id,parentHost")
    paths = client.get_instances_safe("hostInitiatorPath", fields="id,initiator,isLoggedIn")

    init_to_host = {}
    for ini in initiators:
        iid = ini.get("id")
        hid = ini.get("parentHost", {}).get("id") if isinstance(ini.get("parentHost"), dict) else None
        if iid and hid:
            init_to_host[iid] = hid

    host_total_paths = defaultdict(int)
    host_logged_paths = defaultdict(int)
    for pt in paths:
        iid = pt.get("initiator", {}).get("id") if isinstance(pt.get("initiator"), dict) else None
        hid = init_to_host.get(iid)
        if hid:
            host_total_paths[hid] += 1
            if pt.get("isLoggedIn") is True:
                host_logged_paths[hid] += 1

    for h in hosts_list:
        hid = h.get("id")
        if not hid:
            continue
        lines.append(zbx_line(host, f"unity.host.health[{hid}]", safe_int(h.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, f"unity.host.pathsTotal[{hid}]", host_total_paths.get(hid, 0)))
        lines.append(zbx_line(host, f"unity.host.pathsLoggedIn[{hid}]", host_logged_paths.get(hid, 0)))

    reps = client.get_instances_safe("replicationSession", fields="id,health,status,syncState")
    for r in reps:
        rid = r.get("id")
        if not rid:
            continue
        lines.append(zbx_line(host, f"unity.replication.health[{rid}]", safe_int(r.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, f"unity.replication.status[{rid}]", safe_int(r.get("status", 0))))
        lines.append(zbx_line(host, f"unity.replication.syncState[{rid}]", safe_int(r.get("syncState", 0))))

    for n in client.get_instances_safe("nasServer", fields="id,health"):
        if n.get("id"):
            lines.append(zbx_line(host, f"unity.nasserver.health[{n['id']}]", safe_int(n.get("health", {}).get("value", 0))))

    for f in client.get_instances_safe("filesystem", fields="id,health,sizeTotal,sizeUsed,snapsSizeAllocated"):
        fid = f.get("id")
        if not fid:
            continue
        lines.append(zbx_line(host, f"unity.filesystem.health[{fid}]", safe_int(f.get("health", {}).get("value", 0))))
        lines.append(zbx_line(host, f"unity.filesystem.sizeTotal[{fid}]", safe_int(f.get("sizeTotal", 0))))
        lines.append(zbx_line(host, f"unity.filesystem.sizeUsed[{fid}]", safe_int(f.get("sizeUsed", 0))))
        if "snapsSizeAllocated" in f:
            lines.append(zbx_line(host, f"unity.filesystem.snapAllocated[{fid}]", safe_int(f.get("snapsSizeAllocated", 0))))

    for c in client.get_instances_safe("cifsServer", fields="id,health"):
        if c.get("id"):
            lines.append(zbx_line(host, f"unity.cifsserver.health[{c['id']}]", safe_int(c.get("health", {}).get("value", 0))))

    return send_to_zabbix(zbx_server, zbx_port, lines, debug=debug)


def main():
    parser = argparse.ArgumentParser(description="Dell EMC Unity XT Enterprise Collector for Zabbix (7.0 LTS / 8.0+)")
    parser.add_argument("--ip", required=True, help="Unity Management IP or FQDN")
    parser.add_argument("--port", type=int, default=443, help="Unity HTTPS Port (default: 443)")
    parser.add_argument("--user", required=True, help="Unity REST API username")
    parser.add_argument("--password", required=True, help="Unity API password")
    parser.add_argument("--host", required=True, help="Exact Host Name in Zabbix")
    parser.add_argument("--mode", choices=["discovery", "fast", "slow"], required=True, help="Execution mode")
    parser.add_argument("--zbx-server", default="127.0.0.1", help="Zabbix Server/Proxy IP")
    parser.add_argument("--zbx-port", type=int, default=10051, help="Zabbix Server/Proxy Port")
    parser.add_argument("--interval", type=int, default=60, help="Historical interval (kept for CLI compatibility)")
    parser.add_argument("--rt-interval", type=int, default=5, help="Real-time fallback interval in seconds (default: 5)")
    parser.add_argument("--timeout", type=int, default=20, help="HTTP request timeout in seconds")
    parser.add_argument("--debug", action="store_true", help="Print debug output to stderr")
    args = parser.parse_args()

    client = UnityClient(args.ip, args.port, args.user, args.password, timeout=args.timeout, debug=args.debug)
    try:
        client.login()
        if args.mode == "discovery":
            rc = run_discovery(client, args.host, args.zbx_server, args.zbx_port, args.debug)
        elif args.mode == "fast":
            rc = run_fast(client, args.host, args.zbx_server, args.zbx_port, args.rt_interval, args.debug)
        else:
            rc = run_slow(client, args.host, args.zbx_server, args.zbx_port, args.debug)
        print(rc)
        sys.exit(0)
    except Exception:
        if args.debug:
            import traceback
            traceback.print_exc(file=sys.stderr)
        print(1)
        sys.exit(0)
    finally:
        client.logout()


if __name__ == "__main__":
    main()
