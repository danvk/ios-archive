# iOS Message Attachment Extractor

Extract message attachments from an iOS backup.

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
