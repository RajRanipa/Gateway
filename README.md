# Orient ERP Production Gateway

This service provides durable delivery from the Siemens PLC to the ERP:

1. PLC freezes a product snapshot and sets `NodeJS_Read` to `1`.
2. `gateway_main.py` commits the event to SQLite with `synchronous=FULL`.
3. Only after the commit, the Pi writes `NodeJS_Read=2` and verifies it.
4. `sender_service.py` sends leased queue rows to the ERP.
5. A row becomes `SENT` only after the ERP acknowledges that exact `recordId`.

Internet access is not required for capture. Pending records remain in SQLite
and are retried with bounded exponential backoff.

## Install on the Pi

```bash
cd /home/raj_pi_8616/gateway
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

Create `/etc/default/pi-gateway`:

```bash
PLC_IP=192.168.1.108
PLC_SNAPSHOT_LAYOUT=legacy
GATEWAY_ID=pi-gateway-1
GATEWAY_NODE_URL=https://api.orientfibertech.com/gateway/blanket/production
GATEWAY_KEY=replace-with-the-same-secret-used-on-render
GATEWAY_SQLITE_PATH=/home/raj_pi_8616/gateway/state/queue.db
GATEWAY_DATA_DIR=/home/raj_pi_8616/gateway/data
GATEWAY_SEND_THRESHOLD=1
```

With `GATEWAY_SEND_THRESHOLD=1`, every completed PLC record is eligible for
delivery immediately after the durable SQLite commit. Capture wakes the sender
after committing the record, and the sender wakes the printer after committing
the label job. Both workers still poll every 0.5 s by default to pick up missed
wake-ups and retries (`GATEWAY_SENDER_POLL_SEC`, `GATEWAY_PRINTER_POLL_SEC`).
The wake-up sockets use the database directory. No sockets carry records or
labels. If the network or backend was unavailable, recovered records may
still be delivered together in a small batch.

Protect it:

```bash
sudo chown root:root /etc/default/pi-gateway
sudo chmod 600 /etc/default/pi-gateway
```

Install the two units from `systemd/`, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pi-gateway-plc.service
sudo systemctl enable --now pi-gateway-sender.service
```

Deploy with `rsync`, but always exclude `state/`, `data/`, `.env`, `venv/`,
and `.git/`.
The queue database is production data and must never be replaced by deployment.

## Select the PLC snapshot layout

Keep `PLC_SNAPSHOT_LAYOUT=legacy` for the PLC program that exposes `sizeCode`.
Set `PLC_SNAPSHOT_LAYOUT=dimensions` in `/etc/default/pi-gateway` for the
program that exposes separate length, width and thickness fields. Verify the
PLC project matches these byte offsets before changing the setting:

| Source | Length | Width | Thickness | Density | Temperature | Quality | Captured weight |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Scale 1 (DB1) and Scale 2 (DB7) | 138 | 140 | 142 | 144 | 146 | 148.0 | 118 |
| ET (DB12) | 16 | 18 | 20 | 22 | 24 | 26.0 | 28 |

The `dimensions` layout sends dimensions in whole millimetres as
`{"dimensions":{"length":7300,"width":610,"thickness":8}}`. Blanket and
Module Strip captures require all three values. Bulk, Board and ET captures
can leave all three at zero when the product has no dimensions. The expected
quality for each source and the ready and persisted acknowledgement stay the
same.

Deploy a backend that accepts both formats first. Complete any in-flight
capture and confirm all three handshake states are idle (`0`) before switching
the PLC layout and restarting `pi-gateway-plc.service`. Retain the SQLite queue.
It can deliver pending legacy records and new dimension records in the same
batch, using their original record IDs.

### Capture the two HMI packing fields on Scale 1

For each good Blanket roll, the HMI selects a packing type and the number of
individually weighed rolls in one pack. The normal selection is **Plastic Bag,
1**. Node resolves the finished item and its active BOM. The BOM supplies the
specific inner bag SKU and usage for each roll. The HMI operator can use the
same five choices across products with different packaging SKUs.

| `TL_Packing_Type` value | HMI selection | ERP action with an active BOM |
| ---: | --- | --- |
| 1 | Plastic Bag | For capacity 1, issue base packing from the BOM. |
| 2 | Woven Bag – Branded | Match the item's branded woven option at the selected capacity. |
| 3 | Woven Bag – Plain | Match the item's plain woven option at the selected capacity. |
| 4 | Box – Branded | Match the item's branded box option at the selected capacity. |
| 5 | Box – Plain | Match the item's plain box option at the selected capacity. |

On the HMI, `Packing_Type` (`DB9.DBW36`) and `Nos_in_One_Packing`
(`DB9.DBW38`) are the editable INTs in `Parametet_DB`. Both default to 1.
Freeze these values alongside the roll's weight and recipe before enabling
the Pi setting. This ties the label and packaging to the setup used for that
weighing even if the operator changes the next roll's setup immediately.

1. In the offline TIA project, append `Gw_PackingType` and
   `Gw_NosInOnePacking`, in that order, as consecutive `Int` fields in the
   standard-access `DB_Weighing_1` (DB1). Use the same retention as the frozen
   recipe fields. Reuse an existing frozen pair if it already carries these
   exact meanings and consecutive offsets.
2. In `FC_Parameter_Copy_1` (FC3), add two `MOVE` instructions to the Scale 1
   capture copy alongside its other recipe fields.

   | MOVE input | MOVE output |
   | --- | --- |
   | `"Parametet_DB".Packing_Type` | `"DB_Weighing_1".Gw_PackingType` |
   | `"Parametet_DB".Nos_in_One_Packing` | `"DB_Weighing_1".Gw_NosInOnePacking` |

   Check the FC3 call's cross-references in the installed project. In the
   local `RunWeighCycle1` source, `CaptureNormal` calls FC3 and then publishes
   `NodeJS_Read_1 = 1`. If FC3 also runs cyclically in your version, put the
   two MOVEs in the capture branch immediately before READY instead. DB1
   must retain that pair while the Pi persists and acknowledges the record.
3. Compile DB1 and check the absolute offset of each field. The second must
   start two bytes after the first. In the documented dimensions layout,
   `Gw_QualityOk` ends at `148.0`. If the compiler assigns `DB1.DBW150` and
   `DB1.DBW152` to the two fields, set `PLC_SCALE1_HMI_PACKING_OFFSET=150`
   in `/etc/default/pi-gateway`. For a different compiled address, enter the
   first **DB1** byte offset from that project. Keep `PLC_SNAPSHOT_LAYOUT`
   set to the layout already commissioned for the line.
4. In PLCSIM, select **Box – Plain, 2**, capture one roll and hold READY.
   Change the HMI to Plastic Bag, 1. Verify DB9 changes and DB1 still reads
   5 and 2. Resume, clear the scale, and capture the next roll to verify the
   new selection reaches DB1 on that roll. Check the DB7 and DB12 addresses
   against their existing layouts.
5. Deploy the compatible Node and Pi versions. At an empty pack boundary with
   the handshake idle, enable the verified offset and restart the Pi capture
   service. Keep the SQLite database across the change. During commissioning,
   test two consecutive **Box – Plain, 2** rolls against an active BOM and
   a unique approved plain-box option for that item and capacity.

The Pi sends `packingTypeCode` and `unitsPerPack` with the captured event. For
woven or box types with positive capacity it also assigns `packingGroupId` and
one-based `packingMemberNo` in the same SQLite commit. Size, density,
product, temperature, batch (when available), type, capacity, or a gap/reset in
the Scale 1 event sequence can start a new group. A base-only or invalid
selection interrupts the open group. Complete one physical pack at a time per
Scale 1 stream and check the contents of an interrupted pack. Restart and
redelivery preserve each event's original ID, selection, group, and member.

In the two-roll test, each accepted roll produces one inventory receipt, one
BOM issue and one roll label returned to the Pi. With both members posted,
ERP issues the single approved outer box and records the packed rolls. If a
selection has no unique match, the roll still posts with its BOM and prints,
and the owner receives a packing alert for review. With a missing or draft-only
BOM, inventory and label issuance wait for an active BOM. `NodeJS_Read_1 = 2`
confirms durable Pi capture. The ERP response determines label eligibility.

Existing gateways using ERP-issued option codes can keep
`PLC_SCALE1_PACKING_OFFSET`. Its two words carry `packingChoiceCode` and
`unitsPerPack` (option code in the high word of a packed DInt). The SKU's
approved choices are available from `GET /gateway/products/<SKU>/packing-options`.
Configure a single offset to select the installed encoding. Leaving both
settings unset keeps capture compatible with PLCs that have no frozen packing
fields. Previously queued payloads keep their original encoding.

## Required deployment order

1. Deploy the updated Node.js backend.
2. Confirm the backend pre-deploy command `npm run deploy:prepare` completed.
3. Confirm `GET /gateway/test` succeeds with `X-Gateway-Key`.
4. Set the same `GATEWAY_KEY` on the Pi.
5. Stop both Pi services.
6. Back up `queue.db`, deploy this source, and start the capture service.
7. Verify new captures enter `PENDING`.
8. Start the sender and verify per-record acknowledgements.
9. After Item and warehouse matching is verified, set
   `GATEWAY_RECONCILE_ENABLED=true` on the backend to enable automatic repair
   of stored production records whose inventory posting is pending.

The backend posts only to the final Item Master and inventory collections.
If the Pi sender reaches an incompatible backend, it deliberately keeps records
pending because the old response does not acknowledge individual record IDs.

## Gateway response contract

The production endpoint returns batch counters once in `data.summary` and one
acknowledgement per submitted PLC event in `data.recordResults`. An accepted
Blanket label is available only at `recordResults[].printJob` when
`printStatus` is `READY`; it is not duplicated elsewhere in the response.
The sender also understands the previous nested acknowledgement location during
the deployment transition, but new backend responses use the compact layout.

New labels encode only the 16-digit roll serial as Code 128. Update the Pi
sender **and** printer worker before deploying the matching backend. The
updated sender advertises `labelFormat: CODE_128` and works with the old
backend while rolling out. It prints already-queued legacy jobs as barcodes,
without using their trace URLs. If the backend is updated first, it refuses
batches containing printable rolls from an old sender before storing them;
the old sender keeps those PLC events pending and retries after upgrade.

Before a production row is marked `SENT`, every valid `READY` label is stored
in the local SQLite `label_print_jobs` queue. `job_id` is unique, so a backend
`DUPLICATE` acknowledgement can safely recover a response lost in transit while
repeated responses cannot queue the same physical label twice. A printer worker
claims new `PENDING` jobs and sends one label using the same layout as the preview.

## Automatic USB labels

The printer service uses the gateway queue and the TSC printer at `/dev/usb/lp0`.
It defaults to 75 × 48 mm stock with a 3 mm gap. If needed, set
`GATEWAY_PRINTER_DEVICE` or `GATEWAY_PRINTER_GAP_MM` in `/etc/default/pi-gateway`.
The service starts in the `lp` group for access to the printer device.

The printer worker draws the product heading at 16 pt with the bundled Inter
SemiBold font. To use Arial Bold, set `GATEWAY_LABEL_TITLE_FONT` in
`/etc/default/pi-gateway` to the absolute path of the installed Arial Bold font
file and restart `pi-gateway-printer.service`. If the configured font is
unavailable, the worker tries Inter SemiBold and then the printer's built-in font.
After copying a label update to an existing Pi, refresh its virtual environment
with `venv/bin/python -m pip install -r requirements.txt` before restarting the
printer worker.

Once this version is on the Pi, enable the service from `~/gateway`:

```bash
sudo install -m 0644 systemd/pi-gateway-printer.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pi-gateway-printer.service
sudo journalctl -u pi-gateway-printer.service -f
```

For an existing installation, after updating the code during a safe pause,
restart both `pi-gateway-sender.service` and `pi-gateway-printer.service`.
Do not clear the queue, reprint already confirmed labels, or change the
configured printer device or gap as part of the barcode switch.

The first start holds existing pending labels (`auto_print=0`). Produce one new
roll to test automatic printing. Later restarts resume any new labels that were
queued during an outage. If the printer is unavailable before sending, the job
stays `PENDING` with its saved payload, last error, and next retry time. A
completed USB transfer is recorded as `SUBMITTED`. An interrupted transfer is
recorded as `NEEDS_REVIEW` so it can be checked before sending another copy.
`FAILED` indicates malformed data that could not be rendered.

```bash
sqlite3 -readonly state/queue.db \
  "SELECT job_id,status,attempts,auto_print,next_retry_at,last_error FROM label_print_jobs ORDER BY id DESC LIMIT 15;"
```

After checking the printer for a selected job, use `confirm` if the label came
out or `retry` if it is missing. `retry` also releases one held older job.

```bash
venv/bin/python -m printer_worker.printer_service --db state/queue.db confirm 'SERIAL_LABEL:YOUR_SERIAL'
venv/bin/python -m printer_worker.printer_service --db state/queue.db retry 'SERIAL_LABEL:YOUR_SERIAL'
```

## Operational checks

To measure one roll end to end, watch these three logs on the Pi:

```bash
journalctl -u pi-gateway-plc.service -u pi-gateway-sender.service -u pi-gateway-printer.service -o short-iso-precise -f
```

Time from placing the roll until the scale/HMI first shows a frozen, ready
weight separately. Then match the same `recordId` from `gateway_capture_committed`, through the HTTP
round trip (`httpMs`), queueing, and `gateway_label_usb_start`. `nodeMs` is the
server-reported ingest time within the HTTP round trip. Render's
`[gateway:packed-receipt-timing]` reports the stock transaction duration, including
the time spent saving pending low-stock checks (`alertQueueMs`).
Compare the USB start log with when the printer actually moves. The submission
log follows the USB transfer and local status update. Capture logs begin at PLC READY, so those logs do
not measure the scale's settling time. Do not shorten the stability or empty
timers without testing that the same correct weights are captured exactly once.

Before commissioning, compare several normal rolls after the first (cold)
request and separately time a first roll after idle. Confirm that each
eligible roll posts its measured weight, consumes one bag, and prints exactly
one Code 128 label with the recorded serial. Check that rejected rolls do not
print and that pending records and labels still resume after a service restart.

```bash
systemctl status pi-gateway-plc.service --no-pager
systemctl status pi-gateway-sender.service --no-pager
journalctl -u pi-gateway-plc.service -f
journalctl -u pi-gateway-sender.service -f
sqlite3 state/queue.db \
  "select status,count(*) from records group by status;"
```

`QUARANTINED` means the backend explicitly rejected a record as non-retryable.
The row remains on disk for correction and controlled replay.
SENT rows are retained indefinitely by default. Configure
`GATEWAY_SENT_RETENTION_DAYS` only after an external backup policy is operating.

### Investigating slow local storage

These read-only checks can run during production from the gateway directory.

```bash
df -h state
ls -lh state/queue.db*
sudo journalctl -b -u pi-gateway-plc.service -u pi-gateway-sender.service -u pi-gateway-printer.service -g 'gateway_sqlite_slow|gateway_jsonl_slow|gateway_capture_committed|gateway_labels_queued|gateway_label_usb_' -o short-iso-precise -n 80 --no-pager
```

Capture, sender claim and label enqueue operations lasting at least 200 ms
log `gateway_sqlite_slow`. `openMs` covers connection setup, `beginMs` includes
waiting for the SQLite writer lock, and `workMs` covers the statements inside
the transaction. Repeated high `commitMs` or `closeMs` warrants checking disk
latency and WAL checkpoint activity. Keep `synchronous=FULL` and preserve the
database and its WAL and SHM files.

The JSONL backup runs after waking the sender and before PLC acknowledgement.
Backups lasting at least 200 ms log `gateway_jsonl_slow` and can overlap HTTP
delivery. On the printer, `claimMs` precedes rendering. `statusMs` measures
saving the submission result after the USB write.

## Verification

```bash
python3 -m compileall -q .
python3 -m unittest discover -s tests -v
```

git fetch origin
git pull --ff-only origin main
git rev-parse --short HEAD

sudo systemctl restart pi-gateway-plc.service
sudo systemctl restart pi-gateway-sender.service

sudo systemctl status pi-gateway-plc.service --no-pager
sudo systemctl status pi-gateway-sender.service --no-pager
