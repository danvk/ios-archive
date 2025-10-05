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


def get_nearby_message_text(sms_conn: sqlite3.Connection, attachment_rowid: int, chat_identifier: str) -> Optional[str]:
    """Get message text from a nearby message in the same chat if the attachment message has no text."""
    cursor = sms_conn.cursor()

    # First get the message_id and date for this attachment
    cursor.execute("""
        SELECT m.ROWID, m.date
        FROM message m
        JOIN message_attachment_join maj ON m.ROWID = maj.message_id
        WHERE maj.attachment_id = ?
        LIMIT 1
    """, (attachment_rowid,))

    result = cursor.fetchone()
    if not result:
        return None

    message_id, message_date = result

    # Look for messages from the same chat (same handle/phone number) near this date
    # Try messages within 1 minute (60 seconds in iOS timestamp units)
    cursor.execute("""
        SELECT m.text
        FROM message m
        JOIN chat_message_join cmj ON m.ROWID = cmj.message_id
        JOIN chat c ON cmj.chat_id = c.ROWID
        WHERE c.chat_identifier = ?
            AND m.text IS NOT NULL
            AND m.text != ''
            AND ABS(m.date - ?) < 60
            AND m.ROWID != ?
        ORDER BY ABS(m.date - ?)
        LIMIT 1
    """, (chat_identifier, message_date, message_id, message_date))

    result = cursor.fetchone()
    return result[0] if result else None


def check_political_text(message_text: str) -> bool:
    """Check if message text contains political ad indicators."""
    # Check for URL - look for common patterns:
    # - http:// or https://
    # - domain pattern like example.com/path or example.us/path
    has_url = False
    if 'http://' in message_text or 'https://' in message_text:
        has_url = True
    else:
        # Look for domain-like patterns: word.tld/something or word.tld
        # Match common TLDs like .com, .org, .us, .net, etc.
        url_pattern = r'\b\w+\.(com|org|us|net|gov|edu|info|io|to)\b'
        if re.search(url_pattern, message_text, re.IGNORECASE):
            has_url = True

    has_dollar = '$' in message_text

    # Check if last line has fewer than 5 words and contains STOP
    # Find the last non-blank line
    lines = message_text.strip().split('\n')
    last_line = None
    for line in reversed(lines):
        stripped = line.strip()
        if stripped:
            last_line = stripped
            break

    has_stop = not not (last_line and 'STOP' in last_line.upper())

    return has_url or has_dollar or has_stop


def is_political_ad(
    message_text: Optional[str],
    is_from_me: bool,
    is_group_chat: bool,
    has_name: bool,
    filename: str
) -> bool:
    """Determine if an attachment is likely from a political advertisement."""
    # Must be received (not sent)
    if is_from_me:
        return False

    # Must not be from a known contact
    if has_name:
        return False

    # Must not be a group chat
    if is_group_chat:
        return False

    # Must be GIF, JPEG, or PNG (not HEIC)
    ext = Path(filename).suffix.lower()
    if ext not in ['.gif', '.jpeg', '.jpg', '.png']:
        return False

    # Must have message text
    if not message_text:
        return False

    return check_political_text(message_text)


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


def find_camera_roll_same_name(manifest_conn: sqlite3.Connection, filename: str):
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


def find_camera_roll_dupe(manifest_conn: sqlite3.Connection, filename: str, source_file: Path, archive_path: Path):
    for camera_roll_archive_path, camera_roll_relative_path in find_camera_roll_same_name(manifest_conn, filename):
        camera_roll_file = archive_path / camera_roll_archive_path
        if files_are_identical(source_file, camera_roll_file):
            return {
                "camera_roll_path": camera_roll_relative_path,
                "archive_path": str(camera_roll_archive_path)
            }
    return None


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


def extract_attachments(archive_dir: str, output_dir: str, log_file: str, sample_size: Optional[int] = None, political_filter: str = "drop"):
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
    skipped_political = 0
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

        # Convert timestamp to datetime
        dt = ios_timestamp_to_datetime(created_date)

        # Check if this is a group chat (chat_identifier starts with "chat")
        plus_suffix = ""
        has_name = False
        matched_names = []
        is_group_chat = chat_identifier and chat_identifier.startswith("chat")

        if is_group_chat:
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

        # Check if this is a political ad
        # First do quick non-text checks
        is_political = False

        # Only check if it passes the basic criteria
        if not is_from_me and not has_name and not is_group_chat:
            ext = Path(filename).suffix.lower()
            if ext in ['.gif', '.jpeg', '.jpg', '.png']:
                # Now check text - fetch nearby message text if needed
                text_for_political_check = message_text
                if not text_for_political_check:
                    text_for_political_check = get_nearby_message_text(sms_conn, row_id, chat_identifier)

                if text_for_political_check:
                    is_political = check_political_text(text_for_political_check)

        # Check if this file exists in camera roll
        is_duplicate = False
        duplicate_info = find_camera_roll_dupe(
            manifest_conn, filename, source_file, archive_path
        )
        is_duplicate = not not duplicate_info

        # Determine if we should extract this file based on filters
        should_extract = True
        skip_reason = None

        if is_duplicate:
            should_extract = False
            skip_reason = "duplicate"
            skipped_duplicates += 1
        elif political_filter == "drop" and is_political:
            should_extract = False
            skip_reason = "political"
            skipped_political += 1
        elif political_filter == "only" and not is_political:
            should_extract = False
            skip_reason = "not_political"

        # Prepare log entry fields
        original_filename = Path(filename).name
        direction = "sent" if is_from_me else "rec"
        output_filename = f"{dt.strftime('%Y-%m-%d')}-{name_part}{plus_suffix}-{direction}-{original_filename}"
        month_dir = output_path / dt.strftime('%Y-%m')
        dest_file = month_dir / output_filename

        # Extract the file if not filtered
        if should_extract:
            month_dir.mkdir(parents=True, exist_ok=True)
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
            except Exception as e:
                print(f"Error copying {source_file}: {e}")
                should_extract = False
                skip_reason = "error"

        # Always write log entry
        log_entry = {
            "attachment_filename": original_filename,
            "message_text": message_text,
            "matched_names": matched_names if matched_names else None,
            "output_filename": str(dest_file) if should_extract else None,
            "skipped": not should_extract,
            **({"skip_reason": skip_reason} if skip_reason else {}),
            "political": is_political,
            **({"duplicate_info": duplicate_info} if duplicate_info else {})
        }
        log_fp.write(json.dumps(log_entry) + '\n')

    # Close database connections
    manifest_conn.close()
    sms_conn.close()
    addressbook_conn.close()
    log_fp.close()

    print(f"\nExtracted {extracted}/{len(attachments)} attachments to {output_path}")
    print(f"Sent: {sent_count}, Received: {received_count}", file=sys.stderr)
    print(f"Named: {named_count}, Unnamed: {unnamed_count}", file=sys.stderr)
    print(f"Skipped {skipped_duplicates} duplicates found in camera roll", file=sys.stderr)
    if political_filter == "drop":
        print(f"Skipped {skipped_political} political ads", file=sys.stderr)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Extract SMS attachments from iOS backup")
    parser.add_argument("--archive", default="archive", help="Path to iOS backup archive")
    parser.add_argument("--output", default="extracted", help="Output directory")
    parser.add_argument("--log", default="extraction.ndjson", help="Log file in NDJSON format")
    parser.add_argument("--sample", type=int, help="Extract only a random sample of N attachments")
    parser.add_argument("--political", choices=["drop", "keep", "only"], default="drop",
                        help="How to handle political ads: drop (default), keep, or only")

    args = parser.parse_args()

    extract_attachments(args.archive, args.output, args.log, args.sample, args.political)
