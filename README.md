# Dell EMC Unity XT — Enterprise Monitoring for Zabbix & Grafana

Production-grade, single-host monitoring stack for **Dell EMC Unity XT** (380 / 480 / 680 / 880 & All-Flash models) using **Zabbix (7.0 LTS / 8.0+)**, **Grafana**, and a resilient Python REST API collector.

Designed as an open-source enterprise storage monitoring solution that combines **deep SAN performance telemetry**, **complete hardware & environmental health**, **Unisphere active alerts**, **Thin/Thick LUN capacity intelligence**, **multipath redundancy**, and **NAS/Replication monitoring** inside one unified Zabbix host.

---

## Visual Preview — What You Get

### 1. Architecture & Data Flow
![Architecture Flow](docs/screenshots/01-architecture-flow.png)

### 2. Grafana Executive Overview & Mirror Performance
![Grafana Overview](docs/screenshots/02-grafana-overview-performance.png)

### 3. Capacity Intelligence (Thin vs. Thick), Hardware Matrix & Multipath
![Grafana Capacity & Hardware](docs/screenshots/03-grafana-capacity-hardware.png)

### 4. Zabbix 3-Tier Policy (75% / 80% / 85%) & NOC Alerting
![Zabbix NOC Alerting](docs/screenshots/04-zabbix-noc-alerting.png)

---

## What's New in v2.0 (Zabbix 8.0 & Grafana 13 Upgrade)

- **Native 7-Tab Transparent Grafana 13 Dashboard** (`grafana/grafana-dashboard-dell-unity-xt-tabbed-v13.json`):
  - Full `v2beta1` `TabsLayout` redesign with 7 dedicated views, transparent panels, and Top-N descending Bar Gauges.
  - Full **Zabbix 8.0 & Grafana 13 compatibility** (`useTrends: "false"` to avoid Zabbix 8.0 `trend.get` `sortfield` errors, and string-typed function parameters).
  - Fixed **Thick LUNs Real Usage (from vCenter)** deduplication (`reduce → sortBy`) and inverted **Collector Status** mapping (`0 = OK`, `1 = FAIL`).
  - Added **Management HTTPS (443)** reachability & response-time KPI cards.
- **Zabbix Template Enhancements** (`zabbix/zbx-template-dell-unity-xt-rest-api.yaml`):
  - Added **`Management HTTPS Reachability (443)`** (30s) & **`Response Time`** (1m) items + **`Disaster`** outage trigger.
  - Redesigned **dynamic `TRESPASS` triggers** (LUN-count independent): **`Disaster`** when all LUNs run on a single SP, and **`Warning`** on 15m SP ownership change with automatic failback recovery.
  - Promoted 7 critical hardware/link triggers (`Pool`, `DPE`, `BBU`, `LUN` health, `SP needs replacement`, `Active FC/SAS Port LINK DOWN`) to **`Disaster`**.
  - Set `{$HOST.PATHS.MIN} = 2` for clean 2-path multipath alerting and disabled unsupported/fping6 items (`0` unsupported items).
  - Supports **Zabbix Secret Macro (`{$UNITY.API.PASSWORD}`)** so no local `.env` password file is required on Zabbix Proxies.

---

## Compatibility & Version Support

| Component | Supported Versions | Notes |
| :--- | :--- | :--- |
| **Zabbix Server / Proxy** | **7.0 LTS, 7.x, 8.0+ (`7.0+`)** | Exported in `7.0` YAML schema with strict RFC 4122 UUIDv4 identifiers. Zabbix natively forward-imports `7.0` templates and hosts into all newer releases (`7.4`, `8.0`, etc.) with automatic schema conversion. |
| **Grafana** | **10.x / 11.x / 12.x / 13.x** | Requires the official **Zabbix Datasource** plugin (`alexanderzobnin-zabbix-app`). |
| **Dell EMC Unity XT** | **Unity OE 5.x (including 5.5+)** | Automatic HTTP `422` field stripping + automatic `metricValue` → 4-path chunked Real-Time fallback. |
| **Python Runtime** | **Python 3.8 – 3.13+** | Only requires `requests` and `urllib3`. Tested with SELinux Enforcing (`zabbix_script_exec_t`). |

---

## Key Features

- **Enterprise Performance Analytics**
  - Mirror Read (+) / Write (-) IOPS and Throughput charts (array-wide and per-LUN).
  - IOPS-weighted Latency (`ms`) across SPA/SPB, Queue Length contention, and Average I/O Block Size profiling (Random vs. Sequential).
  - Top-10 hotspot detection (Latency, IOPS Noisy Neighbors, Throughput, Queue Length, Physical Disk Latency, Snapshot Overhead).
- **Resilient Unity OE 5.x REST API Collector (`dell_unity_xt_collector.py`)**
  - 3-tier execution architecture: `discovery` (15m), `fast` (1m), `slow` (5m) pushed via `zabbix_sender`.
  - **Automatic Real-Time Fallback:** Probes historical `metricValue` cleanly first; if Unity returns HTTP `500 (0x7d13001)`, automatically switches to chunked `metricRealTimeQuery` batches respecting Unity's strict 4-path limit (`0x7d1410d`), with guaranteed session cleanup in `finally`.
  - **Version-Proof Field Stripping:** Automatically handles HTTP `422` deprecated/unsupported fields across different Unity OE versions.
- **Smart Thin vs. Thick LUN Handling**
  - Separates Thin and Thick LUNs via LLD tags (`provisioning: Thin|Thick`) so Thick LUNs (always 100% allocated on the array) never trigger false capacity alarms or pollute Thin capacity panels.
  - Monitors Snapshot overhead (`%` & count) on both Thin and Thick LUNs.
  - Includes optional Grafana panels to pull real VMFS / OS drive usage for Thick LUNs from VMware vCenter or Zabbix Agent hosts.
- **3-Tier Capacity Alerting Policy (`75% / 80% / 85%`)**
  - Uniform `75% Warning / 80% High / 85% Critical` across System Capacity, Storage Pools, Thin LUNs, and NAS Filesystems, with hysteresis (`-3%`) and trigger dependency chains to prevent alert storms.
  - Hybrid-array friendly disk latency alerting using `percentile(..., 15m, 80)` instead of raw averages to eliminate false alarms from NL-SAS flush spikes.
  - Tier-aware regex context macros for SSD (`5ms/12ms`) vs. Near-Line SAS (`30ms/50ms`) LUNs.
- **Management Availability & Alert Suppression:** Native ICMP ping (`icmpping`) `DISASTER` alerting with automatic dependency suppression across all 6 collector triggers during management network outages.
- **Macro-Driven Multipath Redundancy (`{$HOST.PATHS.MIN}`):** Eliminates false multipath warnings caused by stale `Logged In: No` initiator records in Unisphere, with per-host and regex context macro overrides (e.g. 4-path production clusters vs. 2-path backup hosts).
- **Full Hardware, Alerts & Connectivity Coverage (21 LLD Rules, 102 NOC-Formatted Triggers)**
  - Unisphere Active Alerts (Critical/Error/Warning counts + latest message).
  - Storage Processors, DPE/DAE Enclosures (temperature & power), PSUs, Fans, BBUs, Memory, I/O Modules, LCCs, SSCs, FAST Cache, and SSD write-endurance EOL countdown.
  - FC/Ethernet/SAS port link-down detection (active ports only — zero noise on unused ports), Host Multipath initiator path redundancy, Replication sessions, NAS/CIFS servers, and Filesystems.

---

## Repository Structure

```text
dell-unity-xt-zabbix-grafana/
├── collector/
│   └── dell_unity_xt_collector.py                       # Unified Python REST API collector
├── zabbix/
│   ├── zbx-template-dell-unity-xt-rest-api.yaml         # Zabbix 7.0+ (LTS & 8.0) template (21 LLD rules, 102 triggers)
│   └── zbx-host-example-dell-unity-xt.yaml              # Sanitized example host with 75/80/85% macros
├── grafana/
│   └── grafana-dashboard-dell-unity-xt-tabbed-v13.json  # 7-tab Grafana 13 dashboard (Schema v2)
├── docs/
│   └── screenshots/                                     # Visual architecture & dashboard previews
├── requirements.txt
├── LICENSE
└── README.md
```

---

## Quick Start Deployment

### 1. Install the Collector on Zabbix Server / Proxy

```bash
pip3 install -r requirements.txt

sudo cp collector/dell_unity_xt_collector.py /usr/lib/zabbix/externalscripts/
sudo sed -i 's/\r$//' /usr/lib/zabbix/externalscripts/dell_unity_xt_collector.py
sudo chown zabbix:zabbix /usr/lib/zabbix/externalscripts/dell_unity_xt_collector.py
sudo chmod 755 /usr/lib/zabbix/externalscripts/dell_unity_xt_collector.py

# Required on RHEL / Rocky / AlmaLinux with SELinux Enforcing
sudo restorecon -Rv /usr/lib/zabbix/externalscripts/
```

Ensure `Timeout=30` is configured in `/etc/zabbix/zabbix_server.conf` (recommended if Real-Time fallback activates):

```bash
sudo sed -i 's/^#\?Timeout=.*/Timeout=30/' /etc/zabbix/zabbix_server.conf
sudo systemctl restart zabbix-server
```

Verify `fping` permissions on the Zabbix Server / Proxy so native `icmpping` availability checks succeed:

```bash
FPING_BIN=$(which fping)
sudo chown root:zabbix "$FPING_BIN"
sudo chmod 4710 "$FPING_BIN"
```

### 2. Import the Zabbix Template & Example Host

1. Go to **Data collection → Templates → Import** and import `zabbix/zbx-template-dell-unity-xt-rest-api.yaml` (check both **Create new** and **Update existing**).
2. Go to **Data collection → Hosts → Import** and import `zabbix/zbx-host-example-dell-unity-xt.yaml`.
3. Edit the imported host (`DC1-SAN01-UNITY-XT`):
   - Set your array's real Management IP (replacing `192.0.2.10`).
   - Open the **Macros** tab and set `{$UNITY.API.USER}` and `{$UNITY.API.PASSWORD}` (`SECRET_TEXT`).
   - Customize capacity or latency thresholds if needed.

### 3. Verify Manually Before Waiting for Scheduler

```bash
sudo -u zabbix /usr/lib/zabbix/externalscripts/dell_unity_xt_collector.py \
  --ip <UNITY_MGMT_IP> --user <UNITY_API_USER> --password '<UNITY_API_PASS>' \
  --host "DC1-SAN01-UNITY-XT" --mode discovery --debug

# Wait ~60 seconds for Zabbix LLD to create items, then test fast & slow modes:
sudo -u zabbix /usr/lib/zabbix/externalscripts/dell_unity_xt_collector.py \
  --ip <UNITY_MGMT_IP> --user <UNITY_API_USER> --password '<UNITY_API_PASS>' \
  --host "DC1-SAN01-UNITY-XT" --mode fast --debug

sudo -u zabbix /usr/lib/zabbix/externalscripts/dell_unity_xt_collector.py \
  --ip <UNITY_MGMT_IP> --user <UNITY_API_USER> --password '<UNITY_API_PASS>' \
  --host "DC1-SAN01-UNITY-XT" --mode slow --debug
```

Each command should print `0` on the final line and report `failed: 0` from `zabbix_sender`.

### 4. Import the Grafana Dashboard

1. Open Grafana → **Dashboards → New → Import**.
2. Upload `grafana/grafana-dashboard-dell-unity-xt-tabbed-v13.json`.
3. Select your **Zabbix Datasource**, **Host Group**, and **Unity Storage** host from the top variables, then save the dashboard.

---

## Default Macro Policy (`75% / 80% / 85%`)

| Scope | Warning | High | Critical |
| :--- | :---: | :---: | :---: |
| System Capacity (`{$SYSCAP.USED.*}`) | `75%` | `80%` | `85%` |
| Storage Pools (`{$POOL.USED.*}`) | `75%` | `80%` | `85%` |
| Thin LUNs (`{$LUN.ALLOC.*}`) | `75%` | `80%` | `85%` |
| NAS Filesystems (`{$FS.USED.*}`) | `75%` | `80%` | `85%` |
| SSD Tier LUN Latency (`regex:".*_SSD_.*"`) | `5 ms` | — | `12 ms` |
| NL-SAS Tier LUN Latency (`regex:".*_NL_.*"`) | `30 ms` | — | `50 ms` |
| Physical Disk Latency (`{$DISK.LATENCY.WARN}`, P80 / 15m) | `50 ms` | — | — |
| Host Multipath Minimum (`{$HOST.PATHS.MIN}`) | `4 active paths` (supports `regex` / per-host overrides) | — | — |

Per-object overrides are supported via Zabbix context macros (e.g. `{$POOL.USED.CRIT:"POOL_NAME"}`).

---

## Security Notes

- Always use a **Read-Only** Unisphere account for monitoring.
- Store `{$UNITY.API.PASSWORD}` strictly as **Secret text** inside Zabbix — never hardcode passwords in scripts or commit production host exports to Git.
- Keep `verify=False` only for internal self-signed certificates, or pass your CA bundle path to `requests.Session.verify` in hardened environments.

---

## License

Released under the [MIT License](LICENSE).
