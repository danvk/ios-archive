# iOS Message Attachment Extractor

If your iPhone is running low on storage, iOS will suggest deleting large SMS attachments
to free up space. What's less clear is how you can offload these attachments to some other
storage medium. They're not accessible to other apps like Google Photos.

If you plug your iPhone into a computer and make a backup, your SMS attachments _are_ in
the backup, though they are hard to find. This program extracts them so that you can back
them up wherever you like and safely delete them from your phone.

Usage:

```
uv run extract_sms_attachments.py --archive ~/Library/Application\ Support/MobileSync/Backup/*
```

This will extract all your SMS attachments, grouped by month, into an `extracted` folder.
The file name contains the date and the sender/recipient. More information about each message
is available in the `extraction.ndjson` log file.

- Use `--sample NNN` to extract a random sample of attachments.
- Attachments that are also in your camera roll are dropped.
- Received attachments from unknown numbers are dropped. At least for me, these are almost always political ads. (This behavior can be controlled with `--political`.)

The file names will look something like `2021-06-03-unknown-smith-rec-IMG_3339.jpeg`:

- `2021-06-03`: the date the message was sent or received
- `unknown-smith`: last name - first name or organization.
- `rec`: This photo was received (the alternative is `sent`).
- `IMG_3339.jpeg`: the file name of the original message attachment.

The `extraction.ndjson` file contains more information about the photo, including the text of the message it was attached to. Use `grep` to see additional information for one photo:

```bash
$ grep 2021-06-03-unknown-smith-rec-IMG_3339.jpeg extraction.ndjson
{"attachment_filename": "IMG_3339.jpeg", "message_text": "...", "matched_names": [{"phone": "...", "first": "...", "last": "..."}], "output_filename": "extracted/2021-06/2021-06-03-unknown-smith-rec-IMG_3339.jpeg extraction.ndjson", "skipped": false, "political": false}
```

## Backup structure

An iOS backup is a flat list of files. The file names in the archive folder are
hashes of the true file names. The mapping is in `Manifest.db`, a sqlite database.

```sql
select fileID, domain, relativePath, flags from Files;
```

Your messages are in `Library/SMS/sms.db`. This has `fileID=3d0d7e5fb2ce288813306e4d4636395e047a3d28`,
so this sqlite database can be found in `3d/3d0d7e5fb2ce288813306e4d4636395e047a3d28`
in the archive folder.

Here are some relevant tables from the `sms.db` sqlite database:

- attachment
  - Has filename, created_date (also start_date)
  - dates are ticks since January 1, 2000.
- message_attachment_join
  - message_id + attachment_id (attachment.ROWID)
- message
  - has a “text” field
- chat_message_join
  - joins the chat and message tables
- chat
  - chat_identifier is the other person's phone number
  - account_login is my phone number
- chat_handle_join
  - Joins the chat and handle tables
- handle
  - id is a phone number

So the attachment table has all the attachments. To get the phone number for the
person who sent the attachment, join from attachment -> message -> chat -> handle.

To get a _name_ for the handle, you need to go through the contacts table. This is
`Library/AddressBook/AddressBook.sqlitedb`, aka `31/31bb7ba8914766d4ba40d6dfb6113c8b614be442`.

The tables of interest here are:

- ABPerson
  - Has a `first` and `last` field
- ABPersonFullTextSearch_content
  - `doc_id` column is `ABPerson.ROWID`
  - `c16Phone` contains many variations on phone number, concatenated

So to get a name for a phone number, look for a `c16Phone` that contains it and
then go from `ABPersonFullTextSearch_content.doc_id` -> `ABPerson` and get the
`first` and `last` fields from there.
