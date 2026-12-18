# Domestic Linux & UXDB/Vastbase Field Playbooks

Reusable, battle-tested field templates for domestic Linux (`Kylin V10` / `openEuler`, `x86_64` & `aarch64`) and domestic databases (`UXDB` / `Vastbase`). Contains **no site credentials or production IPs**.

---

## 1. Kylin V10 DevExpress + SkiaSharp Report Designer Font Isolation

### Symptom
Single-report PDF export succeeds (via `ReportFontFallbackService`), but opening Web Report Designer (`POST /DXXRD/GetDesignerModel`) throws:
`System.NullReferenceException at DevExpress.Drawing.Skia.Internal.SkiaSharedFontData..ctor(SKTypeface typeface)`

### Root Cause (Two Layers on Kylin V10 `zh_CN`)
`DXFontEngine.GetFontsInfo()` enumerates every family in `SkiaSystemFontCollection`:
1. **PostScript `Type 1` fonts** (`urw-base35/*.t1`, `X11/fonts/Type1/*.{pfb,pfa}`) return `null` from `SKFontManager.MatchFamily`.
2. **Weak alias overrides** in `/etc/fonts/conf.d/31-cantarell.conf` and `60-overpass.conf` resolve to fallback CJK faces under `zh_CN`, failing Skia's `same_family_names` check and returning `nullptr`.

### Zero-Blast-Radius Fix (Process-Scoped `FONTCONFIG_FILE`)
Never modify `/etc/fonts/` or run global `fc-cache` when sharing a host with other services. Isolate `fontconfig` to `hdis.service` only:

1. **`/home/app/publish/hdis/hdis-fonts.conf`**:
   ```xml
   <?xml version="1.0"?>
   <!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
   <fontconfig>
     <cachedir>/home/app/publish/hdis/.fontconfig-cache</cachedir>
     <include ignore_missing="yes">/etc/fonts/fonts.conf</include>
     <selectfont>
       <rejectfont>
         <pattern><patelt name="fontformat"><string>Type 1</string></patelt></pattern>
         <pattern><patelt name="fontformat"><string>PCF</string></patelt></pattern>
         <pattern><patelt name="fontformat"><string>BDF</string></patelt></pattern>
         <glob>/usr/share/fonts/urw-base35/*</glob>
         <glob>/usr/share/X11/fonts/Type1/*</glob>
         <glob>/usr/share/fonts/cantarell/*</glob>
         <glob>/usr/share/fonts/overpass/*</glob>
       </rejectfont>
     </selectfont>
   </fontconfig>
   ```
2. **`/etc/systemd/system/hdis.service.d/fontconfig.conf`**:
   ```ini
   [Service]
   Environment="FONTCONFIG_PATH=/etc/fonts"
   Environment="FONTCONFIG_FILE=/home/app/publish/hdis/hdis-fonts.conf"
   ```
3. **Pre-restart verification with `libSkiaSharp.so`**:
   Verify `FONTCONFIG_FILE=/home/app/publish/hdis/hdis-fonts.conf fc-list : fontformat | grep -c 'Type 1'` outputs `0`, then `systemctl daemon-reload && systemctl restart hdis.service` and smoke-test `POST http://127.0.0.1:8100/DXXRD/GetDesignerModel`.
   *(Reminder: preserve `hdis-fonts.conf` during full-directory HDIS upgrades.)*

---

## 2. Cross-VLAN Hospital Device TCP Collection (SNAT Detection & Discovery)

### Symptom
Dialysis machines (e.g., Fresenius `4008S`/`5008S` on `:700`) show `ESTABLISHED` TCP connections, but `SRWS_EQUIPMENT` IP matching fails or multiple beds collide.

### Fast Triage
1. **Check for SNAT gateway**:
   ```bash
   ss -tn | grep ':700 '
   ```
   If multiple connections share the **same peer IP** (e.g., a firewall/router address `10.x.x.x` while machines live on `192.168.x.0/24`), cross-VLAN **SNAT** is active and `Socket.RemoteEndPoint` cannot identify individual machines.
2. **Extract real `(SN | LAN IP | MAC)` mapping from `WorkSchedule` logs**:
   ```python
   import glob, re
   prog = re.compile(r'PROGSTART\s+\S+:\s*SN:\s*([A-Za-z0-9_-]+)\s+Mac:\s*([0-9A-Fa-f:-]+)\s+IP:\s*(\d{1,3}(?:\.\d{1,3}){3})')
   did  = re.compile(r'<Id>DMSDID</Id><Val>([A-Za-z0-9_-]+)@(\d{1,3}(?:\.\d{1,3}){3})</Val>')
   sn_r = re.compile(r'<Id>TSSRNB</Id><Val>([A-Za-z0-9_-]+)</Val>')
   by_sn, sns = {}, set()
   for p in sorted(glob.glob('/home/app/publish/workschedule/Log/*/log*.txt')):
       for line in open(p, encoding='utf-8', errors='ignore'):
           for m in prog.finditer(line): by_sn[m.group(1)] = (m.group(3), m.group(2)); sns.add(m.group(1))
           for m in did.finditer(line): by_sn.setdefault(m.group(1), (m.group(2), '')); sns.add(m.group(1))
           for m in sn_r.finditer(line): sns.add(m.group(1))
   for s in sorted(sns):
       ip, mac = by_sn.get(s, ('UNKNOWN', ''))
       print(f"{s}|{ip}|{mac}")
   ```
3. **Requirements for `HD_TREATMENT_ONLINE` persistence**:
   - `WorkSchedule` build must include SNAT payload extraction (`DMSMSG` / `DMSDID` / `TSSRNB` + in-process `SN -> IP` reconnect cache).
   - Valid `project="HOST"` `.cert` whitelist must include the equipment IDs, and `HD_EQUIPMENT` / `SRWS_EQUIPMENT` must have the machine's real LAN `IP` (or `COLLECTION_SERIAL_NUMBER`) populated.

---

## 3. JSONC-Safe Remote `.NET` Connection String Extractor

Field `appsettings.custom.json` files often contain UTF-8 BOM, `//` comments, or trailing commas. Always parse defensively without hardcoding credentials:

```python
import json, re, shlex

raw = open('/home/app/publish/workschedule/appsettings.custom.json', encoding='utf-8-sig').read()
# Strip // and /* */ comments outside string literals, then trailing commas
clean = re.sub(
    r'("(?:\\.|[^"\\])*")|//[^\r\n]*|/\*[\s\S]*?\*/',
    lambda m: m.group(1) if m.group(1) else '',
    raw,
)
clean = re.sub(r',\s*([}\]])', r'\1', clean)
cfg = json.loads(clean)
```

---

## 4. TMon-Free Direct Collection: HDIS `提取 / 补录` FDW SQL Pattern

When a UXDB (`uxdb_fdw`) or Vastbase (`postgres_fdw`) site uses `WorkSchedule` direct device collection into `srws` without TMon:
- Clicking **补录** calls `SELECT * FROM public.get_tdms_all_data(@p0)`
- Clicking **提取** calls `SELECT * FROM public.catch_tdms_data(@p0, @p1)`

### Key Domestic DB Pitfalls to Respect
1. **`orafce` `LEAST` / `GREATEST` NULL propagation**: When `orafce` is installed, `LEAST(a, NULL)` and `GREATEST(a, NULL)` return `NULL` (Oracle semantics) instead of the non-null argument! Always use explicit `CASE WHEN a IS NOT NULL AND b IS NOT NULL THEN ... ELSE COALESCE(a, b) END`.
2. **Identifier casing**:
   - **UXDB** preserves SQL Server quoted UPPERCASE identifiers (`"HD_TREATMENT"`, `"TRAETMENT_DATE"`, `"HD_BED"."EQU_ID"`, `"HD_DEVICE_TREAT_DATA"."ATICOAGULANT_ADD"`).
   - **Vastbase** uses lowercase unquoted identifiers (`hd_treatment`, `traetment_date`, etc.).
3. **Return signature (`29` lowercase columns, serialized via `LowercaseContractResolver` to `HDIS.PAD`)**:
   `id varchar(64), uf numeric, record_time timestamp, blood_flow numeric, venous_pressure numeric, arterial_pressure int4, trans_pressure int4, dialysate_flow numeric, aticoagulant_add numeric, body_temperature numeric, dialysate_temperature numeric, blood_temperature numeric, electrical_conductivity numeric, heart_rate numeric, pulse int4, breathe numeric, systolic_blood_pressure numeric, stretch_pressure numeric, map numeric, uf_rate numeric, ktv numeric, kt numeric, average_clearance numeric, blood_volume numeric, relative_blood_volume numeric, hdf_volume numeric, hdf_rate numeric, rp_fluid_flow numeric, spo2 numeric`
4. **Architecture**:
   - Create read-only foreign schema `srws_fdw` (`"HD_TREATMENT_ONLINE"`, `"HD_BLOOD_PRESSURE"`) via `CREATE EXTENSION IF NOT EXISTS uxdb_fdw;` (or `postgres_fdw` on Vastbase).
   - `public.get_tdms_all_data(p_treatment_id text)` (`LANGUAGE sql STABLE`): resolves treatment -> bed -> equipment (`EQU_ID` / `IP`) and shift neighbor bounds (`prev_down_time` .. `next_up_time`), deduplicates `srws_fdw."HD_TREATMENT_ONLINE"` by minute (`date_trunc('minute', "RECORD_TIME")`), merges nearest cuff BP (`+-3 minutes`) + standalone BP rows, and falls back to `"HD_DEVICE_TREAT_DATA"` if `srws` has 0 rows.
   - `public.catch_tdms_data(p_treatment_id text, p_treat_time_point text)` (`LANGUAGE sql STABLE`): queries `"HD_DEVICE_TREAT_DATA"` up to `cutoff_time` (with latest non-null BP backfill), and when empty automatically falls back to `public.get_tdms_all_data($1)` `<= cutoff_time`.
