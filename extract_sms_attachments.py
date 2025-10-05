#!/usr/bin/env python3
"""Extract SMS attachments from an iOS backup."""

import hashlib
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from tqdm import tqdm


# iOS reference date is January 1, 2001
IOS_EPOCH = datetime(2001, 1, 1)


def ios_timestamp_to_datetime(timestamp: int) -> datetime:
    """Convert iOS timestamp (seconds since Jan 1, 2001) to datetime."""
    return IOS_EPOCH + timedelta(seconds=timestamp)


def normalize_phone_number(phone: str) -> str:
    """Normalize phone number by removing non-digits."""
    return re.sub(r'\D', '', phone)


def find_person_by_phone(addressbook_conn: sqlite3.Connection, phone_number: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Find person's first, last name, and organization by phone number."""
    cursor = addressbook_conn.cursor()

    # Normalize the phone number to digits only
    normalized = normalize_phone_number(phone_number)

    # Try to match the phone number in ABMultiValue
    # Property 3 is phone numbers
    # We'll try matching the last 10 digits (US phone numbers)
    search_pattern = f"%{normalized[-10:]}%"

    cursor.execute("""
        SELECT p.First, p.Last, p.Organization
        FROM ABMultiValue mv
        JOIN ABPerson p ON mv.record_id = p.ROWID
        WHERE mv.property = 3
            AND REPLACE(REPLACE(REPLACE(REPLACE(mv.value, ' ', ''), '-', ''), '(', ''), ')', '') LIKE ?
        LIMIT 1
    """, (search_pattern,))

    result = cursor.fetchone()

    if result:
        return result[0] or "", result[1] or "", result[2] or ""
    return None, None, None


def get_chat_participants(sms_conn: sqlite3.Connection, chat_id: int, addressbook_conn: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
    """Get all participants in a chat by chat_id, returning list of (phone, first, last, organization)."""
    cursor = sms_conn.cursor()

    # Get all handles (phone numbers) for this chat
    cursor.execute("""
        SELECT h.id
        FROM chat_handle_join chj
        JOIN handle h ON chj.handle_id = h.ROWID
        WHERE chj.chat_id = ?
    """, (chat_id,))

    phone_numbers = [row[0] for row in cursor.fetchall()]

    # Look up each phone number in address book
    participants = []
    for phone in phone_numbers:
        first, last, org = find_person_by_phone(addressbook_conn, phone)
        participants.append((phone, first, last, org))

    return participants


def format_chat_name(participants: list[tuple[str, str, str, str]]) -> tuple[str, int]:
    """Format a chat name from participants. Returns (name, extra_count)."""
    if not participants:
        return "unknown", 0

    # Pick the first identifiable participant
    first_participant = None
    for phone, first, last, org in participants:
        if first or last:
            first_participant = f"{last or 'Unknown'}-{first or 'Unknown'}".lower()
            break
        elif org:
            first_participant = org.lower()
            break

    if not first_participant:
        first_participant = "unknown"

    # Count extra participants (beyond the first one)
    extra_count = len(participants) - 1
    return first_participant, extra_count


def get_message_text(sms_conn: sqlite3.Connection, attachment_rowid: int) -> Optional[str]:
    """Get the message text associated with an attachment."""
    cursor = sms_conn.cursor()

    cursor.execute("""
        SELECT m.text
        FROM message m
        JOIN message_attachment_join maj ON m.ROWID = maj.message_id
        WHERE maj.attachment_id = ?
        LIMIT 1
    """, (attachment_rowid,))

    result = cursor.fetchone()

    return result[0] if result else None


def get_attachment_file_path(manifest_conn: sqlite3.Connection, relative_path: str) -> Optional[str]:
    """Get the actual file path in the archive for a given relative path."""
    cursor = manifest_conn.cursor()

    cursor.execute("""
        SELECT fileID
        FROM Files
        WHERE relativePath = ?
    """, (relative_path,))

    result = cursor.fetchone()

    if result:
        file_id = result[0]
        # Files are stored as XX/XXXX... where XX is first 2 chars of hash
        return f"{file_id[:2]}/{file_id}"
    return None


def find_camera_roll_duplicates(manifest_conn: sqlite3.Connection, filename: str):
    """Yield tuples of (archive_path, relative_path) for files with the same name in CameraRollDomain."""
    cursor = manifest_conn.cursor()

    # Extract just the filename without path
    base_filename = Path(filename).name

    cursor.execute("""
        SELECT fileID, relativePath
        FROM Files
        WHERE domain = 'CameraRollDomain'
            AND relativePath LIKE '%' || ?
    """, (base_filename,))

    results = cursor.fetchall()

    for file_id, rel_path in results:
        # Check if the filename matches exactly
        if Path(rel_path).name == base_filename:
            camera_file_path = f"{file_id[:2]}/{file_id}"
            yield Path(camera_file_path), rel_path


def files_are_identical(path1: Path, path2: Path) -> bool:
    """Check if two files are identical by comparing size and checksums."""
    # First check if both files exist
    if not path1.exists() or not path2.exists():
        return False

    # Quick check: compare file sizes
    if path1.stat().st_size != path2.stat().st_size:
        return False

    # Compare checksums (SHA256)
    def get_checksum(filepath: Path) -> str:
        sha256 = hashlib.sha256()
        with open(filepath, 'rb') as f:
            while chunk := f.read(8192):
                sha256.update(chunk)
        return sha256.hexdigest()

    return get_checksum(path1) == get_checksum(path2)


def find_database_path(manifest_conn: sqlite3.Connection, relative_path: str) -> Optional[str]:
    """Find the file ID for a database by its relative path."""
    cursor = manifest_conn.cursor()
    cursor.execute("""
        SELECT fileID
        FROM Files
        WHERE relativePath = ?
    """, (relative_path,))

    result = cursor.fetchone()
    if result:
        file_id = result[0]
        return f"{file_id[:2]}/{file_id}"
    return None


def extract_attachments(archive_dir: str, output_dir: str, log_file: str, sample_size: Optional[int] = None):
    """Extract SMS attachments from iOS backup."""
    archive_path = Path(archive_dir)
    output_path = Path(output_dir)

    # Open Manifest.db first to find other databases
    manifest_db_path = archive_path / "Manifest.db"
    manifest_conn = sqlite3.connect(manifest_db_path)

    # Find SMS and AddressBook database paths from Manifest
    sms_db_file = find_database_path(manifest_conn, "Library/SMS/sms.db")
    addressbook_db_file = find_database_path(manifest_conn, "Library/AddressBook/AddressBook.sqlitedb")

    if not sms_db_file:
        raise FileNotFoundError("Could not find sms.db in Manifest")
    if not addressbook_db_file:
        raise FileNotFoundError("Could not find AddressBook.sqlitedb in Manifest")

    # Open database connections
    sms_db_path = archive_path / sms_db_file
    addressbook_db_path = archive_path / addressbook_db_file

    sms_conn = sqlite3.connect(sms_db_path)
    addressbook_conn = sqlite3.connect(addressbook_db_path)

    # Open log file
    log_fp = open(log_file, 'w')

    # Query attachments
    cursor = sms_conn.cursor()

    # Query to get all image attachments with their associated phone numbers
    query = """
        SELECT DISTINCT
            a.ROWID,
            a.filename,
            a.created_date,
            c.chat_identifier,
            m.is_from_me,
            c.ROWID as chat_id
        FROM attachment a
        JOIN message_attachment_join maj ON a.ROWID = maj.attachment_id
        JOIN message m ON maj.message_id = m.ROWID
        JOIN chat_message_join cmj ON m.ROWID = cmj.message_id
        JOIN chat c ON cmj.chat_id = c.ROWID
        WHERE a.filename IS NOT NULL
            AND a.mime_type LIKE 'image/%'
        ORDER BY RANDOM()
    """

    if sample_size:
        query += f" LIMIT {sample_size}"

    cursor.execute(query)
    attachments = cursor.fetchall()

    print(f"Found {len(attachments)} attachments to extract")

    extracted = 0
    skipped_duplicates = 0
    sent_count = 0
    received_count = 0
    named_count = 0
    unnamed_count = 0

    # Use tqdm progress bar only if not sampling
    iterator = tqdm(attachments, desc="Processing attachments", unit="file") if not sample_size else attachments

    for row_id, filename, created_date, chat_identifier, is_from_me, chat_id in iterator:
        # Remove the ~/ prefix from filename
        relative_path = filename.replace("~/", "")

        # Get the actual file path in the archive
        file_path = get_attachment_file_path(manifest_conn, relative_path)
        if not file_path:
            print(f"Could not find file in manifest: {relative_path}")
            continue

        source_file = archive_path / file_path
        if not source_file.exists():
            print(f"File not found: {source_file}")
            continue

        # Get message text
        message_text = get_message_text(sms_conn, row_id)

        # Check if this file exists in camera roll
        is_duplicate = False
        duplicate_info = None
        for camera_roll_archive_path, camera_roll_relative_path in find_camera_roll_duplicates(manifest_conn, filename):
            camera_roll_file = archive_path / camera_roll_archive_path
            if files_are_identical(source_file, camera_roll_file):
                is_duplicate = True
                duplicate_info = {
                    "camera_roll_path": camera_roll_relative_path,
                    "archive_path": str(camera_roll_archive_path)
                }
                skipped_duplicates += 1
                break

        if is_duplicate:
            # Log the skipped duplicate
            log_entry = {
                "attachment_filename": Path(filename).name,
                "message_text": message_text,
                "matched_names": [],
                "output_filename": None,
                "skipped": True,
                "duplicate_info": duplicate_info
            }
            log_fp.write(json.dumps(log_entry) + '\n')
            continue

        # Convert timestamp to datetime
        dt = ios_timestamp_to_datetime(created_date)

        # Check if this is a group chat (chat_identifier starts with "chat")
        plus_suffix = ""
        has_name = False
        matched_names = []

        if chat_identifier and chat_identifier.startswith("chat"):
            # This is a group chat - get all participants
            participants = get_chat_participants(sms_conn, chat_id, addressbook_conn)
            if participants:
                name_part, extra_count = format_chat_name(participants)
                has_name = True
                if extra_count > 0:
                    plus_suffix = f"-plus{extra_count}"

                # Build matched names list
                for phone, first, last, org in participants:
                    if first or last or org:
                        name_dict = {"phone": phone}
                        if first:
                            name_dict["first"] = first
                        if last:
                            name_dict["last"] = last
                        if org:
                            name_dict["organization"] = org
                        matched_names.append(name_dict)
            else:
                name_part = chat_identifier
                has_name = False
        else:
            # Individual chat - use the phone number from chat_identifier
            first, last, organization = find_person_by_phone(addressbook_conn, chat_identifier)

            # Determine name to use: first/last, then organization, then phone number
            if first or last:
                name_part = f"{last or 'Unknown'}-{first or 'Unknown'}".lower()
                has_name = True
            elif organization:
                name_part = organization.lower()
                has_name = True
            else:
                # Use normalized phone number
                name_part = normalize_phone_number(chat_identifier)
                has_name = False

            # Build matched names list for individual
            if first or last or organization:
                name_dict = {"phone": chat_identifier}
                if first:
                    name_dict["first"] = first
                if last:
                    name_dict["last"] = last
                if organization:
                    name_dict["organization"] = organization
                matched_names.append(name_dict)

        # Clean up the name part (remove special characters)
        name_part = re.sub(r'[^\w-]', '', name_part)

        # Get original filename
        original_filename = Path(filename).name

        # Determine sent/received indicator
        direction = "sent" if is_from_me else "rec"

        # Create output filename: YYYY-MM-DD-last-first[-plusN]-direction-filename.ext
        output_filename = f"{dt.strftime('%Y-%m-%d')}-{name_part}{plus_suffix}-{direction}-{original_filename}"

        # Create output directory: YYYY-MM
        month_dir = output_path / dt.strftime('%Y-%m')
        month_dir.mkdir(parents=True, exist_ok=True)

        # Full output path
        dest_file = month_dir / output_filename

        # Copy the file
        try:
            shutil.copy2(source_file, dest_file)
            extracted += 1
            if is_from_me:
                sent_count += 1
            else:
                received_count += 1
            if has_name:
                named_count += 1
            else:
                unnamed_count += 1

            # Log the extraction
            log_entry = {
                "attachment_filename": Path(filename).name,
                "message_text": message_text,
                "matched_names": matched_names if matched_names else None,
                "output_filename": str(dest_file),
                "skipped": False
            }
            log_fp.write(json.dumps(log_entry) + '\n')
        except Exception as e:
            print(f"Error copying {source_file}: {e}")

    # Close database connections
    manifest_conn.close()
    sms_conn.close()
    addressbook_conn.close()
    log_fp.close()

    print(f"\nExtracted {extracted}/{len(attachments)} attachments to {output_path}")
    print(f"Sent: {sent_count}, Received: {received_count}", file=sys.stderr)
    print(f"Named: {named_count}, Unnamed: {unnamed_count}", file=sys.stderr)
    print(f"Skipped {skipped_duplicates} duplicates found in camera roll", file=sys.stderr)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Extract SMS attachments from iOS backup")
    parser.add_argument("--archive", default="archive", help="Path to iOS backup archive")
    parser.add_argument("--output", default="extracted", help="Output directory")
    parser.add_argument("--log", default="extraction.ndjson", help="Log file in NDJSON format")
    parser.add_argument("--sample", type=int, help="Extract only a random sample of N attachments")

    args = parser.parse_args()

    extract_attachments(args.archive, args.output, args.log, args.sample)
