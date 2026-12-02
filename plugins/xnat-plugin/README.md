# XNAT bridge

Sends patients from Orthanc to XNAT with the same rules as the [xnat-tools](https://github.com/neuro-connect/xnat-tools) scripts, without downloading anything:

- **Whole patient**: the buttons act on the patient of the study (all of their studies in Orthanc), or on the patients of the selected studies.
- **Subject**: the 7-digit `PatientID` is encrypted into the XNAT subject ID (same key and algorithm as `onboard_patient.py`). A subject that does not exist yet is created with `real_id`, `full_name` (`Given Family` from `PatientName`), gender and date of birth. An existing subject is left unchanged.
- **Sessions**: a study already in XNAT (same `StudyInstanceUID`) keeps its label. New studies get the next free labels `<subject>_<MODALITY>_<n>`, in chronological order.
- **Only what is missing is sent**: series that XNAT lacks, or holds with fewer files. Non-image objects (KO, SR, presentation states, raw data…) are skipped, as in the scripts.

## Usage (Orthanc Explorer 2)

| Button | Where | Effect |
|---|---|---|
| ☁↑ *Send this patient to XNAT* | study page, or a selection of studies (list toolbar) | compares, creates the subject if needed, sends what is missing |
| ☁✓ *Compare this patient with XNAT* | study page, or a selection of studies (list toolbar) | compares only, nothing is sent |

Orthanc Explorer 2 has no patient page, so the buttons are on the study page; they still process every study of the patient.

The result is a **label** on each study of the patient, in the study list (reload the page to update it):

| Label | Meaning |
|---|---|
| `XNAT_IN_PROGRESS` | being compared or sent |
| `XNAT_SENT` | sent. XNAT archives a session about 10 minutes after its last file: the patient is compared again automatically 20 minutes after the send |
| `XNAT_OK` | every series of the study is in XNAT |
| `XNAT_PARTIAL` | the study is in XNAT but some series are missing or incomplete: *Send* completes it |
| `XNAT_MISSING` | the study is not in XNAT |
| `XNAT_ERROR` | see the reason in the logs: `docker logs orthanc-orthanc-1 2>&1 \| grep "XNAT bridge"` |

Patients are processed one at a time. During the 20 minutes after a send, the buttons do nothing for that patient (the sessions are not visible in XNAT yet, sending again would create them twice).

Common `XNAT_ERROR` reasons: `PatientID` is not a 7-digit hospital ID (e.g. external patient), the study holds only secondary captures (`OT`: send it with the scripts and `--remap-modality OT=PT`), or XNAT is unreachable / the credentials are wrong.

## How it works

The code is in [xnat_bridge.py](xnat_bridge.py), from top to bottom:

```text
button ──POST /xnat/send or /xnat/compare, {"id"} or {"orthanc-ids"}──► on_button
  for each patient, in the background (one at a time) ──► process_patient ──► compare_or_send
    read_patient     PatientID, name, birth date, sex → XNAT subject ID (encrypted)
    read_studies     the patient's studies from the Orthanc index, as xnat-tools Study objects (no file read)
    xnat-tools       fetch_remote_sessions + build_upload_plan: what XNAT already holds, what is missing
    send only:       create_subject_if_missing, write_files_to_send (only the missing files, to /var/tmp),
                     execute_parallel_upload (XNAT /data/services/import, Direct-Archive)
    set_label        XNAT_* label on each study
  20 minutes after a send ──► compare_after_send: compared again → XNAT_OK
```

- The plugin calls XNAT directly on the Docker network (`http://xnat-web:8080`), so the `orthanc` service joins `xnat-network`.
- What xnat-tools prints (the plan table, the upload report) is written in the Orthanc logs.
- Each comparison and send is recorded in the Orthanc audit logs (user, labels, duration).
- Permissions (`orthanc.json`, `Authorization.ExtraPermissions`): *Send* needs `send` (admin and doctor roles), *Compare* needs `view`.
- The `XNAT_*` labels must be listed in `available-labels` (`permissions.jsonc`): Orthanc Explorer 2's label editor removes from a study every label it does not offer.
- Jobs live in memory: after an Orthanc restart, a study may stay `XNAT_IN_PROGRESS` or `XNAT_SENT`; click *Compare* again.

## Installation

The xnat-tools library is installed in the Orthanc image at build time, from the xnat-tools checkout next to this repository (`docker-compose.yml`: `additional_contexts`, `XNAT_TOOLS_DIR`, default `../xnat-tools`).

1. In XNAT, create a dedicated account (e.g. `orthanc-bridge`) and add it as a **Member** of the project `chusj_patients`.
2. Add to `.env`:

   ```bash
   XNAT_USER=orthanc-bridge
   XNAT_PASS=<password>
   ANONYMIZATION_KEY=<same value as in xnat-tools/.env>   # different key = different subject IDs!
   # optional: XNAT_URL (default http://xnat-web:8080), XNAT_PROJECT (default chusj_patients),
   #           XNAT_COMPARE_AFTER_SEND_MINUTES (default 20)
   ```

3. Rebuild and restart Orthanc, and restart the auth service (it reads `available-labels` at startup):

   ```bash
   docker compose build orthanc
   docker compose up -d orthanc orthanc-auth-service
   docker compose logs orthanc | grep "XNAT bridge"   # → "ready (project chusj_patients, XNAT http://xnat-web:8080)"
   ```

After a change in xnat-tools (e.g. a fix in the comparison), rebuild the image the same way: the library is copied into it, not mounted.

If the library is missing from the image, only this plugin is disabled (`XNAT bridge disabled` in the logs); SurgeryFlow and Epinsight keep working.
