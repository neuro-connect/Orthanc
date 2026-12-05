"""
XNAT bridge: send Orthanc patients to XNAT.

Two buttons in Orthanc Explorer 2 (orthanc.json, "CustomButtons") call this plugin:
    POST /xnat/compare   compare the patient with XNAT (nothing is sent)
    POST /xnat/send      send what XNAT is missing (the XNAT subject is created if needed)
The request names one study ({"id": ...}) or a selection of studies ({"orthanc-ids": [...]}).
The whole patient of each study is processed: all of their studies in Orthanc.

The result is a label on each study of the patient (visible in the study list):
    XNAT_IN_PROGRESS   being compared or sent
    XNAT_SENT          sent; XNAT archives it about 10 minutes later: as soon as XNAT shows it, the patient
                       is compared again
    XNAT_OK            the study is complete in XNAT
    XNAT_PARTIAL       the study is in XNAT but some series are missing
    XNAT_MISSING       the study is not in XNAT
    XNAT_ERROR         see the logs

Follow the progress live, as in the terminal with the upload scripts:
    docker logs -f --since 10m orthanc-orthanc-1 2>&1 | sed -nu 's/.*XNAT bridge: //p'

The XNAT part is done by the xnat-tools library (installed in the Orthanc image), the same code as the
upload scripts: subject ID = encrypted PatientID, sessions named <subject>_<MODALITY>_<n>,
comparison by StudyInstanceUID and SeriesInstanceUID.
"""
import base64
import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

import orthanc

from xnat_tools.anonymizer import PatientAnonymizer
from xnat_tools.client import XnatClient
from xnat_tools.dicom import (
    Study,
    build_upload_plan,
    check_remote_sessions,
    execute_parallel_upload,
    fetch_remote_sessions,
    ignored_sop_class,
    is_ignored_modality,
    select_primary_modality,
)
from xnat_tools.subjects import create_or_update_subject, normalize_gender

PROJECT = os.getenv("XNAT_PROJECT", "chusj_patients")

# XNAT archives a session about 10 minutes after receiving its last file ("sessionArchiveTimeoutInterval").
# After a send, the plugin checks every 30 seconds whether XNAT shows the sent sessions, for at most:
MINUTES_TO_WAIT_FOR_XNAT = int(os.getenv("XNAT_WAIT_MINUTES", "20"))

LABEL_IN_PROGRESS = "XNAT_IN_PROGRESS"
LABEL_SENT = "XNAT_SENT"
LABEL_OK = "XNAT_OK"
LABEL_PARTIAL = "XNAT_PARTIAL"
LABEL_MISSING = "XNAT_MISSING"
LABEL_ERROR = "XNAT_ERROR"

# Status of a study in the xnat-tools plan -> label shown in Orthanc
LABEL_FOR_STATUS = {"DONE": LABEL_OK, "PARTIAL": LABEL_PARTIAL, "NEW": LABEL_MISSING}

# Patients are processed one at a time, in the background.
one_patient_at_a_time = threading.Lock()

# Orthanc patient ID -> (XNAT subject, labels of the sessions just sent). Until XNAT has archived them,
# they are invisible in XNAT: sending again would create them twice, so until then the buttons only compare.
sessions_being_archived = {}


class BridgeError(Exception):
    """A problem that stops the processing of a patient. The message is written in the logs."""


def log(message):
    orthanc.LogWarning(f"XNAT bridge: {message}")


class LogEachLine(io.TextIOBase):
    """Takes the place of the terminal while a patient is processed: each line printed by xnat-tools
    (plan, upload progress) is written in the Orthanc logs as soon as it is complete, so it can be
    followed live with "docker logs -f". xnat-tools sends two sessions at the same time, from two
    threads: each thread keeps its own unfinished line, so their lines do not get mixed."""

    def __init__(self, patient_id):
        self.prefix = f"[{patient_id[:8]}] "
        self.unfinished_line = {}  # thread -> text printed since its last end of line

    def write(self, text):
        thread = threading.get_ident()
        lines = (self.unfinished_line.pop(thread, "") + text).split("\n")
        if lines[-1]:  # no end of line yet: keep it for the next write
            self.unfinished_line[thread] = lines[-1]
        for line in lines[:-1]:
            if line.strip():
                log(self.prefix + line)
        return len(text)


def get_json(uri):
    return json.loads(orthanc.RestApiGet(uri))


def set_label(study_id, label):
    """Show the label on the study, in place of its previous XNAT_* label."""
    for old_label in get_json(f"/studies/{study_id}/labels"):
        if old_label.startswith("XNAT_") and old_label != label:
            orthanc.RestApiDelete(f"/studies/{study_id}/labels/{old_label}")
    orthanc.RestApiPut(f"/studies/{study_id}/labels/{label}", b"")


def study_ids_of_patient(patient_id):
    return get_json(f"/patients/{patient_id}")["Studies"]


# ------------------------------------------------------------------ the patient, as an XNAT subject

def read_patient(patient_id):
    """The patient's data for XNAT, from the DICOM tags stored in Orthanc."""
    tags = get_json(f"/patients/{patient_id}")["MainDicomTags"]

    real_id = tags.get("PatientID", "").strip()
    if not re.fullmatch(r"\d{7}", real_id):
        raise BridgeError(f"PatientID '{real_id}' is not a 7-digit hospital ID: no XNAT subject ID can be built")

    # DICOM writes names "FAMILY^GIVEN^MIDDLE", XNAT uses "Given Middle Family"
    name_parts = tags.get("PatientName", "").split("=")[0].split("^") + ["", "", ""]
    family, given, middle = [part.strip() for part in name_parts[:3]]
    full_name = " ".join(part for part in (given, middle, family) if part)
    if full_name.isupper():
        full_name = full_name.title()

    # DICOM writes dates "YYYYMMDD", XNAT uses "YYYY-MM-DD"
    birth_date = tags.get("PatientBirthDate", "").strip()
    if re.fullmatch(r"\d{8}", birth_date):
        birth_date = f"{birth_date[:4]}-{birth_date[4:6]}-{birth_date[6:]}"
    else:
        birth_date = None

    try:
        gender = normalize_gender(tags.get("PatientSex"))
    except ValueError:
        gender = None

    return {
        "real_id": real_id,
        "subject_id": PatientAnonymizer().encrypt_id(real_id),
        "full_name": full_name or None,
        "birth_date": birth_date,
        "gender": gender,
    }


def create_subject_if_missing(client, patient):
    response = client.get(f"/data/projects/{PROJECT}/subjects/{patient['subject_id']}", params={"format": "json"})
    if response.status_code == 200:
        return  # the subject exists: it is left as is
    if response.status_code != 404:
        raise BridgeError(f"XNAT answered HTTP {response.status_code} for subject {patient['subject_id']}")
    created = create_or_update_subject(client, PROJECT, patient["subject_id"], patient["real_id"],
                                       patient["full_name"], patient["birth_date"], patient["gender"])
    if not created:
        raise BridgeError(f"XNAT refused to create subject {patient['subject_id']}")
    print(f"   Subject {patient['subject_id']} created in XNAT.")


# ------------------------------------------------------------------ the patient's studies, as xnat-tools sees them

def part_name(series_tags, modality):
    """Name of a series in the upload, like the upload script: S<number>_<description>."""
    number = str(series_tags.get("SeriesNumber", "")).strip() or "0"
    description = re.sub(r"[^A-Za-z0-9_-]+", "_", series_tags.get("SeriesDescription", "") or modality).strip("_")
    return f"S{number}_{description[:25] or 'Series'}"


def is_non_image(instance_id):
    """Reports, key objects, presentation states...: not sent, like with the upload script."""
    try:
        sop_class = orthanc.RestApiGet(f"/instances/{instance_id}/metadata/SopClassUid").decode()
    except Exception:
        return False
    return ignored_sop_class(sop_class) is not None


def read_studies(patient_id, staging_folder):
    """
    Read the patient's studies from the Orthanc index (no file is copied here).
    Each instance only gets the path where it will be written if XNAT needs it: <staging>/<series>/<id>.dcm

    Returns three dictionaries:
        studies        StudyInstanceUID -> xnat_tools Study (what the upload script builds from a folder)
        orthanc_ids    StudyInstanceUID -> Orthanc study ID
        not_sendable   Orthanc study ID -> reason
    """
    studies, orthanc_ids, not_sendable = {}, {}, {}

    for study_id in study_ids_of_patient(patient_id):
        study_tags = get_json(f"/studies/{study_id}")["MainDicomTags"]
        study = Study(
            uid=study_tags["StudyInstanceUID"].strip(),
            study_date=study_tags.get("StudyDate", "").strip(),
            study_time=study_tags.get("StudyTime", "").strip(),
        )

        for series in get_json(f"/studies/{study_id}/series"):
            series_tags = series["MainDicomTags"]
            modality = series_tags.get("Modality", "").strip().upper()
            if is_ignored_modality(modality):
                continue
            part = part_name(series_tags, modality)
            series_uid = series_tags.get("SeriesInstanceUID", "").strip() or part
            for instance_id in series["Instances"]:
                if is_non_image(instance_id):
                    continue
                path = staging_folder / part / f"{instance_id}.dcm"
                study.parts[part].append(path)
                study.series[series_uid].append(path)
                study.series_part[series_uid] = part
                study.modalities.add(modality)

        if not study.series:
            not_sendable[study_id] = "no image series (only reports, key objects...)"
        elif select_primary_modality(study.modalities) == "OT":
            not_sendable[study_id] = "secondary captures only (OT): send it with the upload script and --remap-modality"
        else:
            studies[study.uid] = study
            orthanc_ids[study.uid] = study_id

    return studies, orthanc_ids, not_sendable


def write_files_to_send(plans):
    """Copy from Orthanc only the files that XNAT is missing (the path ends with the instance ID)."""
    for plan in plans:
        print(f"   {plan.label}: copying {plan.files_to_send} file(s) from Orthanc...")
        for paths in plan.to_send.values():
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(orthanc.RestApiGet(f"/instances/{path.stem}/file"))


# ------------------------------------------------------------------ compare / send one patient

def compare_or_send(action, patient_id, staging_folder):
    """Returns the label of each study: {Orthanc study ID: label}. Prints go to the logs."""
    patient = read_patient(patient_id)
    studies, orthanc_ids, not_sendable = read_studies(patient_id, staging_folder)

    labels = {}
    for study_id, reason in not_sendable.items():
        print(f"   Study {study_id} cannot be sent: {reason}")
        labels[study_id] = LABEL_ERROR
    if not studies:
        return labels

    # 1. Compare with what XNAT holds for this subject (same code as the upload script)
    client = XnatClient()
    remote_sessions = fetch_remote_sessions(client, PROJECT, patient["subject_id"])
    try:
        check_remote_sessions(remote_sessions)
    except SystemExit:  # xnat-tools stops the script here
        raise BridgeError("this subject has XNAT sessions without StudyInstanceUID: check them in XNAT")
    plans = build_upload_plan(studies, patient["subject_id"], remote_sessions=remote_sessions)

    for plan in plans:
        labels[orthanc_ids[plan.study.uid]] = LABEL_FOR_STATUS[plan.status]

    plans_to_send = [plan for plan in plans if plan.to_send]

    # Sent a few minutes ago: what XNAT does not show yet is still being archived, never send it twice.
    if patient_id in sessions_being_archived:
        if not plans_to_send:
            print("   Everything sent is now in XNAT.")
            sessions_being_archived.pop(patient_id, None)
            return labels
        print(f"   Sent recently: XNAT is still archiving {', '.join(plan.label for plan in plans_to_send)}. "
              f"Nothing is sent again; compared again automatically as soon as XNAT shows them.")
        for plan in plans_to_send:
            labels[orthanc_ids[plan.study.uid]] = LABEL_SENT
        return labels

    if action == "compare" or not plans_to_send:
        return labels

    # 2. Send what is missing
    create_subject_if_missing(client, patient)
    write_files_to_send(plans_to_send)
    all_accepted = execute_parallel_upload(client, PROJECT, patient["subject_id"], plans_to_send, workers=2,
                                           wait_timeout=0)
    if not all_accepted:
        raise BridgeError("XNAT refused some files: see the upload report above, then send again")

    for plan in plans_to_send:
        labels[orthanc_ids[plan.study.uid]] = LABEL_SENT
    sessions_being_archived[patient_id] = (patient["subject_id"], [plan.label for plan in plans_to_send])
    return labels


def wait_until_xnat_shows_them(patient_id):
    """Step 4 of the upload scripts: every 30 seconds, show which sent sessions XNAT already shows."""
    subject_id, session_labels = sessions_being_archived[patient_id]
    prefix = f"[{patient_id[:8]}] "
    log(prefix + f"4. Waiting for XNAT to archive {len(session_labels)} session(s) "
                 f"(about 10 min, at most {MINUTES_TO_WAIT_FOR_XNAT} min)...")
    client = XnatClient()
    started = time.time()
    while True:
        time.sleep(30)
        seconds = round(time.time() - started)
        try:
            response = client.get(f"/data/projects/{PROJECT}/subjects/{subject_id}/experiments",
                                  params={"format": "json"})
            visible = {experiment["label"] for experiment in response.json()["ResultSet"]["Result"]}
        except Exception as exception:
            log(prefix + f"   [{seconds:>4}s] could not ask XNAT ({exception.__class__.__name__}), retrying...")
            continue
        pending = [label for label in session_labels if label not in visible]
        log(prefix + f"   [{seconds:>4}s] {len(session_labels) - len(pending)}/{len(session_labels)} visible"
                     f" | Pending: {', '.join(pending) or '-'}")
        if not pending:
            log(prefix + "5. [ALL DONE] All sessions are visible in XNAT.")
            return
        if seconds >= MINUTES_TO_WAIT_FOR_XNAT * 60:
            log(prefix + f"5. [TIMEOUT] still not visible after {MINUTES_TO_WAIT_FOR_XNAT} min: {', '.join(pending)}"
                         " (see the XNAT prearchive)")
            return


def process_patient(action, patient_id, user):
    with one_patient_at_a_time:
        log(f"{action} patient {patient_id}: started")
        started = time.time()
        already_waiting_for_xnat = patient_id in sessions_being_archived
        staging_folder = Path(tempfile.mkdtemp(prefix="xnat-bridge-", dir="/var/tmp"))
        try:
            with contextlib.redirect_stdout(LogEachLine(patient_id)):  # print() -> Orthanc logs, line by line
                labels = compare_or_send(action, patient_id, staging_folder)
            error = None
        except BridgeError as exception:
            error = str(exception)
        except BaseException as exception:  # also SystemExit, raised by xnat-tools when its configuration is missing
            error = f"{exception.__class__.__name__}: {exception}"
        finally:
            shutil.rmtree(staging_folder, ignore_errors=True)

        if error:
            labels = {study_id: LABEL_ERROR for study_id in study_ids_of_patient(patient_id)}
            log(f"{action} patient {patient_id}: ERROR {error}")
        for study_id, label in labels.items():
            set_label(study_id, label)

        summary = {"labels": sorted(labels.values()), "error": error, "seconds": round(time.time() - started)}
        log(f"{action} patient {patient_id}: {json.dumps(summary)}")
        try:
            orthanc.EmitAuditLog("XNAT", user, orthanc.ResourceType.PATIENT, patient_id, f"XNAT {action}",
                                 json.dumps(summary))
        except Exception:
            pass  # audit logs need the authorization plugin

    # After a send: wait for XNAT outside the lock (other patients can be processed meanwhile), then compare
    just_sent = patient_id in sessions_being_archived and not already_waiting_for_xnat
    if action == "send" and just_sent:
        wait_until_xnat_shows_them(patient_id)
        sessions_being_archived.pop(patient_id, None)
        process_patient("compare", patient_id, user)


# ------------------------------------------------------------------ buttons

def user_name(request):
    """Keycloak user name, read from the token already checked by the authorization plugin."""
    try:
        payload = request["headers"]["token"].split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))["preferred_username"]
    except Exception:
        return ""


def on_button(output, uri, **request):
    if request["method"] != "POST":
        output.SendMethodNotAllowed("POST")
        return
    action = "send" if uri.endswith("/send") else "compare"

    try:
        body = json.loads(request["body"])
        study_ids = body.get("orthanc-ids") or [body["id"]]
        patient_ids = {get_json(f"/studies/{study_id}")["ParentPatient"] for study_id in study_ids}
    except Exception:
        output.SendHttpStatus(400, 'expected {"id": "<study>"} or {"orthanc-ids": ["<study>", ...]}')
        return

    user = user_name(request)
    for patient_id in sorted(patient_ids):
        for study_id in study_ids_of_patient(patient_id):
            set_label(study_id, LABEL_IN_PROGRESS)
        threading.Thread(target=process_patient, args=(action, patient_id, user), daemon=True).start()

    output.AnswerBuffer(json.dumps({"action": action, "patients": sorted(patient_ids)}), "application/json")


orthanc.RegisterRestCallback("/xnat/(compare|send)", on_button)
log(f"ready (project {PROJECT}, XNAT {os.getenv('XNAT_URL', '?')})")
