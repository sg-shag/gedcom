#!/usr/bin/env python3
"""Export Genotek tree data to GEDCOM.

This script is the live Genotek export entrypoint.
It supports:
- local config or interactive auth
- tree loading
- family reconstruction from edges
- meaningful comment extraction
- attachment manifesting
- resumable chunked downloads
- GEDCOM generation to export.ged with media records
"""

import argparse
import getpass
import json
import os
import re
import socket
import sys
import time
from collections import defaultdict
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = Path(__file__).resolve().parent.parent
FILES_DIR = BASE / "files"
STATE_DIR = FILES_DIR / ".export-state"
OUTPUT_PATH = BASE / "export.ged"
TREE_CACHE_PATH = STATE_DIR / "tree.json"
CONFIG_PATHS = [
    BASE / ".genotek-export.json",
    BASE / "scripts" / ".genotek-export.json",
]

API_CALL_COUNTER = 0

GEDCOM_MONTHS = {
    1: "JAN",
    2: "FEB",
    3: "MAR",
    4: "APR",
    5: "MAY",
    6: "JUN",
    7: "JUL",
    8: "AUG",
    9: "SEP",
    10: "OCT",
    11: "NOV",
    12: "DEC",
}

COMMENT_PREFIX_BLOCKLIST = (
    "Object:",
    "Address:",
    "File:",
    "Residence",
    "Birth ",
    "Death ",
    "Burial ",
    "Place:",
)

ATTACHMENT_EVENT_TYPES = {"file", "image"}


def parse_args():
    parser = argparse.ArgumentParser(description="Export Genotek tree to GEDCOM")
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Choose run mode interactively",
    )
    parser.add_argument(
        "--from-state",
        action="store_true",
        help="Generate GEDCOM from cached state only (no API calls)",
    )
    parser.add_argument(
        "--phases",
        default="tree,comments,gedcom",
        help="Comma-separated phases: tree,comments,files,gedcom",
    )
    parser.add_argument(
        "--refresh-tree",
        action="store_true",
        help="Force tree refresh from API instead of reusing cached tree",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="Path to local JSON config with username/password or access token",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help="Path to output GEDCOM file",
    )
    parser.add_argument(
        "--comments-delay",
        type=float,
        default=0.2,
        help="Delay in seconds between per-card comment requests",
    )
    parser.add_argument(
        "--progress-interval",
        type=int,
        default=10,
        help="How many cards to process between progress logs and state checkpoints",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Fail instead of prompting for missing credentials",
    )
    parser.add_argument(
        "--download-files",
        action="store_true",
        help="Download discovered attachments into files/ and include media links in GEDCOM",
    )
    parser.add_argument(
        "--manifest-only",
        action="store_true",
        help="Refresh tree/comment/attachment state without generating GEDCOM or downloading files",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Resume downloads from saved manifest state without refetching tree/comments or regenerating GEDCOM",
    )
    parser.add_argument(
        "--download-chunk-size",
        type=int,
        default=10,
        help="Number of attachments to download before pausing",
    )
    parser.add_argument(
        "--download-pause",
        type=float,
        default=3.0,
        help="Pause in seconds between download chunks",
    )
    parser.add_argument(
        "--download-timeout",
        type=int,
        default=30,
        help="Per-file download timeout in seconds",
    )
    parser.add_argument(
        "--tree-timeout",
        type=int,
        default=300,
        help="Timeout in seconds for the initial tree fetch",
    )
    parser.add_argument(
        "--comments-timeout",
        type=int,
        default=30,
        help="Timeout in seconds for each per-card comments request",
    )
    parser.add_argument(
        "--comments-retries",
        type=int,
        default=2,
        help="Retries for per-card comments request when API returns an error",
    )
    parser.add_argument(
        "--comments-start-index",
        type=int,
        help="1-based card index to start comments phase from (overrides resume point if larger)",
    )
    parser.add_argument(
        "--comments-end-index",
        type=int,
        help="1-based card index to stop comments phase at (for targeted refetch)",
    )
    parser.add_argument(
        "--resume-comments",
        dest="resume_comments",
        action="store_true",
        default=True,
        help="Resume comments phase from saved card_progress.json when possible",
    )
    parser.add_argument(
        "--no-resume-comments",
        dest="resume_comments",
        action="store_false",
        help="Restart comments phase from the first card",
    )
    return parser.parse_args()


def load_json(path):
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_config(args, require_auth=True):
    config = {}
    candidate_paths = []
    if args.config:
        candidate_paths.append(args.config)
    candidate_paths.extend(CONFIG_PATHS)

    for path in candidate_paths:
        if path.exists():
            config = load_json(path)
            config["_config_path"] = str(path)
            break

    username = config.get("username") or os.environ.get("GENOTEK_USERNAME")
    password = config.get("password") or os.environ.get("GENOTEK_PASSWORD")
    token = config.get("access_token") or os.environ.get("GENOTEK_ACCESS_TOKEN")
    patient_id = config.get("patient_id") or os.environ.get("GENOTEK_PATIENT_ID")
    submitter_name = config.get("submitter_name") or "Genotek Export"

    if token:
        return {
            "access_token": token,
            "patient_id": str(patient_id) if patient_id else None,
            "submitter_name": submitter_name,
            "config_path": config.get("_config_path"),
        }

    if username and password:
        return {
            "username": username,
            "password": password,
            "patient_id": str(patient_id) if patient_id else None,
            "submitter_name": submitter_name,
            "config_path": config.get("_config_path"),
        }

    if not require_auth:
        return {
            "patient_id": str(patient_id) if patient_id else None,
            "submitter_name": submitter_name,
            "config_path": config.get("_config_path"),
        }

    if args.no_prompt:
        raise RuntimeError("Missing Genotek credentials and prompting is disabled")

    print("Missing config or credentials; prompting for local auth.")
    username = input("Genotek username: ").strip()
    password = getpass.getpass("Genotek password: ").strip()
    patient_value = input("Patient ID (leave blank to use current account patient): ").strip()
    submitter_value = input("Submitter name [Genotek Export]: ").strip()
    return {
        "username": username,
        "password": password,
        "patient_id": patient_value or None,
        "submitter_name": submitter_value or "Genotek Export",
        "config_path": config.get("_config_path"),
    }


def api(method, path, data=None, timeout=30, token=None):
    global API_CALL_COUNTER
    API_CALL_COUNTER += 1
    call_id = API_CALL_COUNTER
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(data).encode() if data is not None else None
    request = Request(f"https://lk2-back.genotek.ru{path}", data=body, headers=headers, method=method)
    started = time.time()
    print(f"[api:{call_id}] {method} {path}")
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = response.read()
            status = getattr(response, "status", 200)
            print(f"[api:{call_id}] OK {status} in {time.time() - started:.2f}s")
            return json.loads(payload) if payload else None
    except HTTPError as exc:
        body_preview = exc.read().decode(errors="replace")[:500]
        print(f"[api:{call_id}] FAIL HTTP {exc.code} in {time.time() - started:.2f}s")
        return {"_error": f"HTTP {exc.code}", "_body": body_preview}
    except URLError as exc:
        print(f"[api:{call_id}] FAIL URL error in {time.time() - started:.2f}s: {exc.reason}")
        return {"_error": f"URL error: {exc.reason}"}
    except (TimeoutError, socket.timeout) as exc:
        print(f"[api:{call_id}] FAIL timeout in {time.time() - started:.2f}s: {exc}")
        return {"_error": f"timeout: {exc}"}


def api_download_bytes(path, timeout=30, token=None):
    global API_CALL_COUNTER
    API_CALL_COUNTER += 1
    call_id = API_CALL_COUNTER
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"https://lk2-back.genotek.ru{path}", headers=headers)
    started = time.time()
    print(f"[api:{call_id}] GET {path}")
    try:
        with urlopen(request, timeout=timeout) as response:
            data = response.read()
            status = getattr(response, "status", 200)
            print(f"[api:{call_id}] OK {status} in {time.time() - started:.2f}s")
            return data
    except HTTPError as exc:
        body_preview = exc.read().decode(errors="replace")[:200]
        print(f"[api:{call_id}] FAIL HTTP {exc.code} in {time.time() - started:.2f}s")
        raise RuntimeError(f"HTTP {exc.code}: {body_preview}") from exc
    except URLError as exc:
        print(f"[api:{call_id}] FAIL URL error in {time.time() - started:.2f}s: {exc.reason}")
        raise RuntimeError(f"URL error: {exc.reason}") from exc


def login(config):
    if config.get("access_token") and config.get("patient_id"):
        return config["access_token"], str(config["patient_id"])

    auth_payload = {
        "username": config["username"],
        "password": config["password"],
        "not_remember": False,
        "application": "web",
    }
    data = api("POST", "/api/v1/auth", auth_payload, timeout=30)
    if not isinstance(data, dict) or "_error" in data:
        message = data.get("_error") if isinstance(data, dict) else "unknown auth error"
        raise RuntimeError(f"Failed to login: {message}")

    token = data["user"]["access_token"]
    patient_id = config.get("patient_id") or str(data["user"]["current_patient_id"])
    return token, str(patient_id)


def ensure_runtime_dirs():
    FILES_DIR.mkdir(exist_ok=True)
    STATE_DIR.mkdir(exist_ok=True)


def parse_phase_list(raw_value):
    allowed = {"tree", "comments", "files", "gedcom"}
    phases = []
    for value in (raw_value or "").split(","):
        phase = value.strip().lower()
        if not phase:
            continue
        if phase not in allowed:
            raise RuntimeError(f"Unknown phase: {phase}")
        if phase not in phases:
            phases.append(phase)
    return phases


def resolve_phase_plan(args):
    if args.from_state:
        return ["gedcom"]
    if args.download_only:
        return ["files"]
    if args.manifest_only:
        return ["tree", "comments"]

    phases = parse_phase_list(args.phases)
    if not phases:
        phases = ["tree", "comments", "gedcom"]

    if args.download_files and "files" not in phases:
        if "gedcom" in phases:
            phases.insert(phases.index("gedcom"), "files")
        else:
            phases.append("files")
    return phases


def write_tree_cache(patient_id, tree):
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "patient_id": str(patient_id),
        "tree": tree,
    }
    with TREE_CACHE_PATH.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)


def load_tree_cache(patient_id):
    if not TREE_CACHE_PATH.exists():
        return None
    payload = load_json(TREE_CACHE_PATH)
    if str(payload.get("patient_id")) != str(patient_id):
        return None
    tree = payload.get("tree")
    if not isinstance(tree, dict):
        return None
    return tree


def get_tree_with_cache(token, patient_id, timeout_seconds, refresh=False):
    if not refresh:
        cached_tree = load_tree_cache(patient_id)
        if cached_tree:
            print(f"Using cached tree from {TREE_CACHE_PATH}")
            return cached_tree
    print("Fetching tree from API...")
    tree = load_tree(token, patient_id, timeout_seconds)
    write_tree_cache(patient_id, tree)
    print(f"Saved tree cache to {TREE_CACHE_PATH}")
    return tree


def fdate(date_list):
    if not date_list or not date_list[0].get("year"):
        return ""
    item = date_list[0]
    year = item["year"]
    month = item.get("month", 0)
    day = item.get("day", 0)
    if day and month:
        return f"{day} {GEDCOM_MONTHS.get(month, str(month).zfill(2))} {year}"
    return str(year)


def sanitize(text):
    return re.sub(r"\s+", " ", (text or "").replace("\r", " ").replace("\n", " ")).strip()


def is_meaningful_comment(text):
    normalized = sanitize(text)
    if len(normalized) < 30:
        return False
    if "sites-cf.mhcache.com" in normalized:
        return False
    if normalized.startswith(COMMENT_PREFIX_BLOCKLIST):
        return False
    return True


def first_value(value):
    if isinstance(value, list):
        return value[0] if value else ""
    return value or ""


def normalize_urn(value):
    if not value:
        return None
    return value[1:] if value.startswith("/") else value


def classify_attachment(file_data):
    source_name = sanitize(file_data.get("source_filename", "")).lower()
    file_type = sanitize(file_data.get("type", "")).lower()
    if "gen_task_answer" in source_name:
        return "archive"
    if source_name.startswith("photo"):
        return "photo"
    if source_name.endswith((".pdf", ".doc", ".docx", ".txt")):
        return "document"
    if file_type == "image":
        return "image"
    return "file"


def slugify(value, fallback="file"):
    normalized = re.sub(r"[^0-9A-Za-zА-Яа-я._-]+", "_", value or "")
    normalized = re.sub(r"_+", "_", normalized).strip("._")
    return normalized or fallback


def pick_download_urn(record):
    urns = record["urns"]
    if record["attachment_kind"] == "photo":
        preferred = [urns.get("original")]
    else:
        preferred = [
            urns.get("original"),
            urns.get("improved"),
            urns.get("preview_original"),
            urns.get("preview_improved"),
            urns.get("thumbnail_original"),
        ]
    for urn in preferred:
        if urn:
            return urn
    return None


def infer_extension(record):
    candidates = [record.get("source_filename", ""), record["urns"].get("original") or ""]
    for candidate in candidates:
        suffix = Path(candidate).suffix.lower()
        if suffix:
            return suffix
    return ".bin"


def attachment_basename(record):
    source_name = record.get("source_filename") or ""
    stem = Path(source_name).stem if source_name else ""
    if stem:
        return slugify(stem, fallback=record["attachment_kind"])
    return slugify(str(record.get("file_id") or record["attachment_kind"]), fallback=record["attachment_kind"])


def build_output_name(record, used_names):
    primary_gid = (record.get("linked_gedcom_ids") or ["UNMAPPED"])[0]
    base_name = attachment_basename(record)
    extension = infer_extension(record)
    candidate = f"{primary_gid}_{record['attachment_kind']}_{base_name}{extension}"
    suffix = 2
    while candidate in used_names:
        candidate = f"{primary_gid}_{record['attachment_kind']}_{base_name}_{suffix}{extension}"
        suffix += 1
    used_names.add(candidate)
    return candidate


def build_attachment_record(item, current_card_id, gedcom_ids):
    file_data = item.get("file") or {}
    links = file_data.get("links") or {}
    original_urn = normalize_urn(links.get("original"))
    preview = file_data.get("preview") or {}
    thumbnail = file_data.get("thumbnail") or {}
    related_card_ids = []
    for person in file_data.get("persons") or []:
        for card_id in person.get("card_id") or []:
            if card_id not in related_card_ids:
                related_card_ids.append(card_id)
    if current_card_id not in related_card_ids:
        related_card_ids.insert(0, current_card_id)

    owner_ids = [gedcom_ids[card_id] for card_id in related_card_ids if card_id in gedcom_ids]
    source_filename = sanitize(file_data.get("source_filename", ""))
    file_id = file_data.get("id") or original_urn or source_filename
    record = {
        "event_type": item.get("type"),
        "attachment_kind": classify_attachment(file_data),
        "file_id": file_id,
        "source_filename": source_filename,
        "notes": sanitize(file_data.get("notes", "")),
        "file_type": sanitize(file_data.get("type", "")),
        "created": item.get("created") or {},
        "linked_card_ids": related_card_ids,
        "linked_gedcom_ids": owner_ids,
        "urns": {
            "original": original_urn,
            "improved": normalize_urn(links.get("improved")),
            "bw": normalize_urn(links.get("bw")),
            "preview_original": normalize_urn(preview.get("original")),
            "preview_improved": normalize_urn(preview.get("improved")),
            "preview_bw": normalize_urn(preview.get("bw")),
            "thumbnail_original": normalize_urn(thumbnail.get("original")),
            "thumbnail_improved": normalize_urn(thumbnail.get("improved")),
            "thumbnail_bw": normalize_urn(thumbnail.get("bw")),
        },
    }
    record["download_urn"] = pick_download_urn(record)
    return record


def load_card_exports(
    token,
    patient_id,
    tree_id,
    person_nodes,
    gedcom_ids,
    delay_seconds,
    progress_interval,
    comments_timeout,
    comments_retries,
    resume_start,
    comments_end,
    initial_person_notes,
    initial_card_attachments,
    initial_attachment_manifest,
):
    person_notes = dict(initial_person_notes or {})
    card_attachments = dict(initial_card_attachments or {})
    attachment_manifest = dict(initial_attachment_manifest or {})
    bulk_comments_by_node = {}
    total_cards = len(person_nodes)
    if resume_start > total_cards:
        resume_start = total_cards
    if comments_end is None or comments_end > total_cards:
        comments_end = total_cards
    if comments_end < resume_start:
        print(f"  nothing to process: start={resume_start} end={comments_end}")
        return person_notes, card_attachments, attachment_manifest

    if resume_start > 1:
        print(f"  resuming comments from card {resume_start}/{total_cards}")

    for index, person_id in enumerate(person_nodes, start=1):
        if index < resume_start:
            continue
        if index > comments_end:
            break

        comments = None
        if person_id in bulk_comments_by_node:
            print(f"  card {index}/{total_cards} node={person_id}: using bulk comments cache")
            comments = bulk_comments_by_node.get(person_id) or []
        else:
            print(f"  card {index}/{total_cards} node={person_id}: requesting comments")
            attempts = max(1, comments_retries + 1)
            for attempt in range(1, attempts + 1):
                comments = api(
                    "POST",
                    f"/api/v1/tree/{patient_id}/comments",
                    {"treeId": tree_id, "nodeId": person_id},
                    timeout=comments_timeout,
                    token=token,
                )
                if isinstance(comments, list):
                    break

                if isinstance(comments, dict):
                    bulk_candidate = {
                        node_id: events
                        for node_id, events in comments.items()
                        if isinstance(events, list)
                    }
                    if bulk_candidate:
                        bulk_comments_by_node.update(bulk_candidate)
                        print(
                            f"    detected bulk comments payload for {len(bulk_candidate)} nodes"
                        )
                        comments = bulk_comments_by_node.get(person_id) or []
                        break

                if attempt < attempts:
                    err_text = comments.get("_error") if isinstance(comments, dict) else "non-list response"
                    print(f"    retry {attempt}/{attempts - 1} after error: {err_text}")

        notes_found = 0
        attachments_found = 0
        if isinstance(comments, list):
            notes = []
            attachment_refs = []
            for item in comments:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "comment":
                    text = ((item.get("comment") or {}).get("text", "") or "")
                    if is_meaningful_comment(text):
                        notes.append(text)
                elif item.get("type") in ATTACHMENT_EVENT_TYPES and item.get("file"):
                    record = build_attachment_record(item, person_id, gedcom_ids)
                    attachment_refs.append(record["file_id"])
                    attachment_manifest[record["file_id"]] = record
            if notes:
                person_notes[person_id] = notes
            if attachment_refs:
                card_attachments[person_id] = attachment_refs
            notes_found = len(notes)
            attachments_found = len(attachment_refs)
        else:
            err_text = comments.get("_error") if isinstance(comments, dict) else "non-list response"
            print(f"    warning: comments unavailable for node={person_id}: {err_text}")

        print(
            f"    done card {index}/{total_cards}: +{notes_found} notes, +{attachments_found} attachments"
        )

        # Persist after each card so interrupted runs can resume with minimal rework.
        write_card_progress(index, total_cards, len(person_notes), len(attachment_manifest))
        if progress_interval > 0 and index % progress_interval == 0:
            write_attachment_state(attachment_manifest, card_attachments, gedcom_ids)
            print(
                f"  ... {index}/{total_cards} cards "
                f"({len(person_notes)} with notes, {len(attachment_manifest)} attachments)"
            )
        time.sleep(delay_seconds)
    write_attachment_state(attachment_manifest, card_attachments, gedcom_ids)
    write_card_progress(total_cards, total_cards, len(person_notes), len(attachment_manifest))
    return person_notes, card_attachments, attachment_manifest


def load_tree(token, patient_id, timeout_seconds):
    tree = api(
        "POST",
        f"/api/v1/genealogy-graph/{patient_id}?rand=1",
        {"cardId": False, "full": True, "addImaginary": False},
        timeout=timeout_seconds,
        token=token,
    )
    if not isinstance(tree, dict) or "_error" in tree:
        message = tree.get("_error") if isinstance(tree, dict) else "unknown tree error"
        raise RuntimeError(f"Failed to load tree: {message}")
    return tree


def build_tree_model(tree):
    nodes = tree["data"]["nodes"]
    edges = tree["data"]["edges"]

    person_nodes = {}
    family_nodes = {}
    for node in nodes:
        if node["type"] == "FAMILY":
            family_nodes[node["id"]] = node
        elif node.get("card"):
            person_nodes[node["id"]] = node

    edge_index = defaultdict(list)
    for edge in edges:
        edge_index[edge["from"]].append(edge["to"])
        edge_index[edge["to"]].append(edge["from"])

    families = []
    for family_id in family_nodes:
        connected = edge_index.get(family_id, [])
        parts = family_id.replace("fake_", "").split("_")
        parents = [node_id for node_id in connected if node_id in person_nodes and node_id in parts]
        children = [node_id for node_id in connected if node_id in person_nodes and node_id not in parts]
        families.append({"id": family_id, "parents": parents, "children": children})

    gedcom_ids = {person_id: f"I{index + 1}" for index, person_id in enumerate(person_nodes)}
    return person_nodes, family_nodes, families, gedcom_ids


def build_person_record(card, person_id, notes):
    given = f"{first_value(card.get('name'))} {first_value(card.get('middleName'))}".strip()
    surname = first_value(card.get("surname"))
    maiden = first_value(card.get("maidenName"))
    gender = card.get("gender", "")
    birthplace = first_value(card.get("birthplace"))
    deathplace = first_value(card.get("deathplace"))
    occupation = first_value(card.get("occupation"))

    note_value = " | ".join(sanitize(value) for value in notes)
    if len(note_value) > 2000:
        note_value = note_value[:1997] + "..."

    return {
        "id": person_id,
        "given": given,
        "surname": surname,
        "maiden": maiden,
        "gender": gender,
        "birthdate": fdate(card.get("birthdate", [])),
        "birthplace": birthplace,
        "deathdate": fdate(card.get("deathdate", [])),
        "deathplace": deathplace,
        "occupation": sanitize(occupation),
        "note": note_value,
    }


def build_export_people(person_nodes, gedcom_ids, person_notes):
    export_people = {}
    for node_id, gid in gedcom_ids.items():
        export_people[node_id] = build_person_record(
            person_nodes[node_id]["card"],
            gid,
            person_notes.get(node_id, []),
        )
    return export_people


def write_attachment_state(attachment_manifest, card_attachments, gedcom_ids):
    manifest_path = STATE_DIR / "attachment_manifest.json"
    attachments_by_person_path = STATE_DIR / "attachments_by_person.json"

    sorted_manifest = dict(sorted(attachment_manifest.items(), key=lambda item: item[0]))
    manifest_payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "attachment_count": len(sorted_manifest),
        "attachments": sorted_manifest,
    }
    attachments_by_person = {
        gedcom_ids[card_id]: attachment_ids
        for card_id, attachment_ids in sorted(card_attachments.items(), key=lambda item: int(gedcom_ids[item[0]][1:]))
        if card_id in gedcom_ids
    }

    with manifest_path.open("w", encoding="utf-8") as handle:
        json.dump(manifest_payload, handle, ensure_ascii=False, indent=2)
    with attachments_by_person_path.open("w", encoding="utf-8") as handle:
        json.dump(attachments_by_person, handle, ensure_ascii=False, indent=2)


def write_card_progress(processed_cards, total_cards, noted_cards, attachment_count):
    progress_path = STATE_DIR / "card_progress.json"
    payload = {
        "processed_cards": processed_cards,
        "total_cards": total_cards,
        "noted_cards": noted_cards,
        "attachment_count": attachment_count,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with progress_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)


def load_comments_resume_start(total_cards):
    progress_path = STATE_DIR / "card_progress.json"
    if not progress_path.exists():
        return 1
    try:
        payload = load_json(progress_path)
    except Exception:
        return 1

    processed = payload.get("processed_cards")
    if not isinstance(processed, int):
        return 1
    if processed < 1:
        return 1
    if processed >= total_cards:
        return total_cards
    return processed + 1


def load_attachment_manifest_state():
    manifest_path = STATE_DIR / "attachment_manifest.json"
    if not manifest_path.exists():
        raise RuntimeError("Missing attachment manifest state; run a full export first")

    payload = load_json(manifest_path)
    attachments = payload.get("attachments")
    if not isinstance(attachments, dict):
        raise RuntimeError("Attachment manifest state is invalid")
    return attachments


def load_export_state():
    state_path = STATE_DIR / "state.json"
    if not state_path.exists():
        raise RuntimeError("Missing state.json; run tree/comments phases first")
    payload = load_json(state_path)
    required = ("cards", "families", "gedcom_ids", "tree_id")
    for key in required:
        if key not in payload:
            raise RuntimeError(f"state.json is missing required key: {key}")
    return payload


def load_optional_export_state():
    state_path = STATE_DIR / "state.json"
    if not state_path.exists():
        return None
    try:
        return load_export_state()
    except Exception:
        return None


def load_download_index():
    index_path = STATE_DIR / "download_index.json"
    if not index_path.exists():
        return {}
    return load_json(index_path)


def write_download_index(index):
    index_path = STATE_DIR / "download_index.json"
    with index_path.open("w", encoding="utf-8") as handle:
        json.dump(index, handle, ensure_ascii=False, indent=2)


def write_full_state(
    tree_id,
    patient_id,
    person_nodes,
    families,
    gedcom_ids,
    person_notes,
    card_attachments,
    attachment_manifest,
    submitter_name,
    config_path,
):
    state_path = STATE_DIR / "state.json"
    cards = {node_id: person_nodes[node_id].get("card", {}) for node_id in sorted(person_nodes)}
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "patient_id": patient_id,
        "tree_id": tree_id,
        "submitter_name": submitter_name,
        "config_path": config_path,
        "counts": {
            "persons": len(person_nodes),
            "families": len(families),
            "noted_persons": len(person_notes),
            "attachments": len(attachment_manifest),
        },
        "cards": cards,
        "person_notes": person_notes,
        "card_attachments": card_attachments,
        "gedcom_ids": gedcom_ids,
        "families": families,
        "attachment_manifest": attachment_manifest,
    }
    with state_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)


def download_attachment(token, patient_id, record, destination_path, timeout_seconds):
    urn = record.get("download_urn")
    if not urn:
        return {"status": "skipped", "error": "no download URN"}
    path = f"/api/v1/tree/{patient_id}/get-image/?urn=/{urn}"
    try:
        data = api_download_bytes(path, timeout=timeout_seconds, token=token)
    except RuntimeError as exc:
        return {"status": "failed", "error": str(exc)}
    if not data:
        return {"status": "failed", "error": "empty response"}
    destination_path.write_bytes(data)
    return {"status": "downloaded", "size": len(data)}


def download_attachments(token, patient_id, attachment_manifest, chunk_size, pause_seconds, timeout_seconds):
    used_names = set()
    download_index = load_download_index()
    for item in download_index.values():
        local_name = item.get("local_name")
        if local_name:
            used_names.add(local_name)

    records = [attachment_manifest[key] for key in sorted(attachment_manifest)]
    completed_in_run = 0
    for index, record in enumerate(records, start=1):
        state = download_index.get(record["file_id"], {})
        local_name = state.get("local_name") or build_output_name(record, used_names)
        local_path = FILES_DIR / local_name

        if state.get("status") == "downloaded" and local_path.exists():
            download_index[record["file_id"]] = {
                **state,
                "local_name": local_name,
                "local_path": f"files/{local_name}",
                "download_urn": record.get("download_urn"),
            }
            continue

        result = download_attachment(token, patient_id, record, local_path, timeout_seconds)

        download_index[record["file_id"]] = {
            "status": result["status"],
            "error": result.get("error"),
            "size": result.get("size"),
            "local_name": local_name,
            "local_path": f"files/{local_name}",
            "download_urn": record.get("download_urn"),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        write_download_index(download_index)

        if result["status"] == "failed" and local_path.exists():
            local_path.unlink()

        completed_in_run += 1
        if chunk_size > 0 and completed_in_run % chunk_size == 0 and index < len(records):
            print(f"  downloaded {completed_in_run}/{len(records)} attachments, pausing {pause_seconds}s")
            time.sleep(pause_seconds)

    return download_index


def build_media_index(attachment_manifest, download_index, export_people):
    person_names = {
        person["id"]: f"{person['given']} {person['surname']}".strip()
        for person in export_people.values()
    }
    media_by_person = defaultdict(list)
    media_records = []
    media_counter = 1

    for file_id, state in sorted(download_index.items()):
        if state.get("status") != "downloaded":
            continue
        record = attachment_manifest.get(file_id)
        if not record:
            continue

        media_id = f"M{media_counter}"
        media_counter += 1
        owner_gid = (record.get("linked_gedcom_ids") or ["UNMAPPED"])[0]
        title_bits = [
            person_names.get(owner_gid, owner_gid),
            record.get("notes"),
            record.get("source_filename"),
        ]
        media_record = {
            "id": media_id,
            "file": state.get("local_path"),
            "form": infer_extension(record).lstrip("."),
            "title": " - ".join(bit for bit in title_bits if bit),
            "owners": record.get("linked_gedcom_ids") or [],
        }
        media_records.append(media_record)
        for owner in media_record["owners"]:
            media_by_person[owner].append(media_id)

    return media_by_person, media_records


def gedcom_lines(export_people, families, gedcom_ids, submitter_name, media_by_person=None, media_records=None):
    lines = []
    append = lines.append
    media_by_person = media_by_person or {}
    media_records = media_records or []

    append("0 HEAD")
    append("1 GEDC")
    append("2 VERS 5.5.1")
    append("2 FORM LINEAGE-LINKED")
    append("1 CHAR UTF-8")
    append("1 LANG Russian")
    append("1 SOUR GENOTEK")
    append("2 NAME Genotek.ru")
    append("2 VERS 5.5.1")
    append(f"1 DATE {time.strftime('%d %b %Y').upper()}")
    append("1 SUBM @SUBM@")
    append("0 @SUBM@ SUBM")
    append(f"1 NAME {submitter_name}")

    for node_id, gid in sorted(gedcom_ids.items(), key=lambda item: int(item[1][1:])):
        person = export_people[node_id]
        append(f"0 @{gid}@ INDI")
        append(f"1 NAME {person['given']} /{person['surname']}/")
        append(f"2 GIVN {person['given']}")
        append(f"2 SURN {person['surname']}")
        if person["maiden"] and person["maiden"] != person["surname"]:
            append(f"2 _MARNM {person['maiden']}")
        if person["gender"] == "Male":
            append("1 SEX M")
        elif person["gender"] == "Female":
            append("1 SEX F")

        if person["birthdate"]:
            append("1 BIRT")
            append(f"2 DATE {person['birthdate']}")
            if person["birthplace"]:
                append(f"2 PLAC {person['birthplace']}")

        if person["deathdate"]:
            append("1 DEAT Y")
            append(f"2 DATE {person['deathdate']}")
            if person["deathplace"]:
                append(f"2 PLAC {person['deathplace']}")

        if person["occupation"]:
            append(f"1 OCCU {person['occupation']}")

        if person["note"]:
            append(f"1 NOTE {person['note']}")

        for media_id in media_by_person.get(gid, []):
            append(f"1 OBJE @{media_id}@")

    append("")

    for index, family in enumerate(families, start=1):
        if not family["parents"] and not family["children"]:
            continue
        append(f"0 @F{index}@ FAM")
        for parent in family["parents"]:
            if parent not in export_people:
                continue
            gender = export_people[parent]["gender"]
            if gender == "Male" or (gender != "Female" and family["parents"].index(parent) == 0):
                append(f"1 HUSB @{gedcom_ids[parent]}@")
            else:
                append(f"1 WIFE @{gedcom_ids[parent]}@")
        for child in family["children"]:
            if child in export_people:
                append(f"1 CHIL @{gedcom_ids[child]}@")

    append("")
    for media_record in media_records:
        append(f"0 @{media_record['id']}@ OBJE")
        append(f"1 FILE {media_record['file']}")
        append(f"2 FORM {media_record['form']}")
        if media_record["title"]:
            append(f"1 TITL {sanitize(media_record['title'])}")

    append("")
    append("0 TRLR")
    return lines


def write_runtime_summary(tree_id, patient_id, person_nodes, families, notes, attachment_manifest, config_path):
    summary = {
        "patient_id": patient_id,
        "tree_id": tree_id,
        "person_count": len(person_nodes),
        "family_count": len(families),
        "noted_person_count": len(notes),
        "attachment_count": len(attachment_manifest),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "config_path": config_path,
    }
    summary_path = STATE_DIR / "last_tree_summary.json"
    with summary_path.open("w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)


def build_export_people_from_state(state_payload):
    cards = state_payload.get("cards") or {}
    person_notes = state_payload.get("person_notes") or {}
    gedcom_ids = state_payload.get("gedcom_ids") or {}
    export_people = {}
    for node_id, gid in gedcom_ids.items():
        card = cards.get(node_id)
        if not isinstance(card, dict):
            continue
        export_people[node_id] = build_person_record(card, gid, person_notes.get(node_id, []))
    return export_people


def choose_mode_interactive(args):
    print("\nSelect run mode:")
    print("  1) Full export (tree, comments, gedcom)")
    print("  2) Tree only (cache and state)")
    print("  3) Comments only")
    print("  4) Files only")
    print("  5) GEDCOM only from state (no API)")
    choice = input("Mode [1]: ").strip() or "1"

    args.from_state = False
    if choice == "2":
        args.phases = "tree"
    elif choice == "3":
        args.phases = "comments"
    elif choice == "4":
        args.phases = "files"
    elif choice == "5":
        args.phases = "gedcom"
        args.from_state = True
    else:
        args.phases = "tree,comments,gedcom"


def run_gedcom_from_state(args, config):
    print("\nPhase: gedcom")
    state_payload = load_export_state()
    gedcom_ids = state_payload.get("gedcom_ids") or {}
    families = state_payload.get("families") or []
    attachment_manifest = state_payload.get("attachment_manifest") or {}
    export_people = build_export_people_from_state(state_payload)

    media_by_person = {}
    media_records = []
    if attachment_manifest:
        download_index = load_download_index()
        media_by_person, media_records = build_media_index(attachment_manifest, download_index, export_people)

    submitter_name = state_payload.get("submitter_name") or config.get("submitter_name") or "Genotek Export"
    lines = gedcom_lines(
        export_people,
        families,
        gedcom_ids,
        submitter_name,
        media_by_person=media_by_person,
        media_records=media_records,
    )
    args.output.write_text("\n".join(lines), encoding="utf-8")
    print(f"  Wrote {args.output}")
    print(
        f"  {len(export_people)} persons, {len(families)} families, "
        f"{len(media_records)} media objects"
    )
    print(f"  state: {STATE_DIR}")


def main():
    args = parse_args()
    os.chdir(BASE)
    ensure_runtime_dirs()

    if args.interactive:
        choose_mode_interactive(args)

    if args.download_only and not args.download_files:
        args.download_files = True

    phase_plan = resolve_phase_plan(args)
    print(f"Phase plan: {', '.join(phase_plan)}")

    needs_api = any(phase in {"tree", "comments", "files"} for phase in phase_plan)
    print("Loading local export config...")
    config = load_config(args, require_auth=needs_api)
    if config.get("config_path"):
        print(f"  using {config['config_path']}")

    if args.from_state and not needs_api:
        run_gedcom_from_state(args, config)
        return

    token = None
    patient_id = config.get("patient_id")
    if needs_api:
        print("Logging in to Genotek...")
        token, patient_id = login(config)
        print(f"  OK patient={patient_id}")

    state_payload = load_optional_export_state() or {}

    if "tree" in phase_plan:
        print("\nPhase: tree")
        tree = get_tree_with_cache(token, patient_id, args.tree_timeout, refresh=args.refresh_tree)
        tree_id = tree["data"]["treeId"]
        person_nodes, _family_nodes, families, gedcom_ids = build_tree_model(tree)
        print(f"  {len(person_nodes)} persons, {len(families)} families")

        person_notes = state_payload.get("person_notes") or {}
        card_attachments = state_payload.get("card_attachments") or {}
        attachment_manifest = state_payload.get("attachment_manifest") or {}

        write_attachment_state(attachment_manifest, card_attachments, gedcom_ids)
        write_full_state(
            tree_id,
            patient_id,
            person_nodes,
            families,
            gedcom_ids,
            person_notes,
            card_attachments,
            attachment_manifest,
            config["submitter_name"],
            config.get("config_path"),
        )
        write_runtime_summary(
            tree_id,
            patient_id,
            person_nodes,
            families,
            person_notes,
            attachment_manifest,
            config.get("config_path"),
        )
        state_payload = load_export_state()
        print(f"  Core state saved: {STATE_DIR / 'state.json'}")

    if "comments" in phase_plan:
        print("\nPhase: comments")
        if not state_payload:
            state_payload = load_export_state()
        tree_id = state_payload.get("tree_id")
        cards = state_payload.get("cards") or {}
        person_nodes = {node_id: {"card": card} for node_id, card in cards.items() if isinstance(card, dict)}
        families = state_payload.get("families") or []
        gedcom_ids = state_payload.get("gedcom_ids") or {}
        if not tree_id or not person_nodes or not gedcom_ids:
            raise RuntimeError("Missing tree state; run tree phase first")

        resume_start = 1
        if args.resume_comments:
            resume_start = load_comments_resume_start(len(person_nodes))
        if args.comments_start_index:
            resume_start = args.comments_start_index
        comments_end = args.comments_end_index

        has_prior_comments_state = bool(state_payload.get("person_notes") or state_payload.get("attachment_manifest"))
        if resume_start > 1 and not has_prior_comments_state:
            print(
                "  resume point detected but prior comments state is empty; "
                "restarting comments from card 1 to avoid partial export"
            )
            resume_start = 1

        person_notes, card_attachments, attachment_manifest = load_card_exports(
            token,
            patient_id,
            tree_id,
            person_nodes,
            gedcom_ids,
            args.comments_delay,
            args.progress_interval,
            args.comments_timeout,
            args.comments_retries,
            resume_start,
            comments_end,
            state_payload.get("person_notes") or {},
            state_payload.get("card_attachments") or {},
            state_payload.get("attachment_manifest") or {},
        )
        print(
            f"  Done: {len(person_notes)} persons with notes, "
            f"{len(attachment_manifest)} attachments discovered"
        )

        write_attachment_state(attachment_manifest, card_attachments, gedcom_ids)
        write_full_state(
            tree_id,
            patient_id,
            person_nodes,
            families,
            gedcom_ids,
            person_notes,
            card_attachments,
            attachment_manifest,
            config["submitter_name"],
            config.get("config_path"),
        )
        write_runtime_summary(
            tree_id,
            patient_id,
            person_nodes,
            families,
            person_notes,
            attachment_manifest,
            config.get("config_path"),
        )
        state_payload = load_export_state()

    if "files" in phase_plan:
        print("\nPhase: files")
        if not state_payload:
            state_payload = load_export_state()
        attachment_manifest = (state_payload.get("attachment_manifest") or {})
        if not attachment_manifest:
            attachment_manifest = load_attachment_manifest_state()
        if not attachment_manifest:
            raise RuntimeError("Missing attachment manifest; run comments phase first")

        download_index = download_attachments(
            token,
            patient_id,
            attachment_manifest,
            args.download_chunk_size,
            args.download_pause,
            args.download_timeout,
        )
        downloaded_count = sum(1 for item in download_index.values() if item.get("status") == "downloaded")
        failed_count = sum(1 for item in download_index.values() if item.get("status") == "failed")
        skipped_count = sum(1 for item in download_index.values() if item.get("status") == "skipped")
        print(f"  Done: {downloaded_count} downloaded, {failed_count} failed, {skipped_count} skipped")

    if "gedcom" in phase_plan:
        run_gedcom_from_state(args, config)
        return

    print("\nRequested phases complete")
    print(f"  state: {STATE_DIR}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Interrupted")
    except Exception as exc:
        sys.exit(f"ERROR: {exc}")