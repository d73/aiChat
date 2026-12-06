# Upload layout cutover and rollback

The upload URL stays `/uploads/<file>`. A new installation uses its instance's `data/uploads/`. Before cutover, an installation with only a legacy `uploads/` directory continues to use it. If the launcher previously used an upload directory in its caller folder, that directory remains in use when it is the only legacy root. If both legacy folders exist, choose an explicit override or reconcile the two before starting. Explicit `upload_dir`, `--upload-dir`, and `DCHATROOM_UPLOAD_DIR` settings retain their existing path resolution.

## Before cutover

Create a JSON inventory of every instance using the installation. Record its effective absolute data directory and explicit upload directory. Use `null` for an instance that uses the default and record its absolute `launch_dir` (the working directory when the instance starts). The tool checks the legacy path from that directory independently of the operator's current directory. The tool refuses to split a shared legacy directory or migrate an explicit upload override.

```json
[
  {"data_dir": "C:/example/dChatroom/data", "upload_dir": null, "launch_dir": "C:/example/dChatroom"},
  {"data_dir": "C:/example/other-data", "upload_dir": "C:/example/other-uploads"}
]
```

Run the dry run on a disposable copy first. For a live cutover, obtain operator approval and stop every server and upload writer for this installation. Complete any pending rotation or Job ZIP expiry recovery against the active upload root before proceeding.

```powershell
python -B tools/migrate_upload_layout.py --root "C:\example\dChatroom" --instances "C:\example\upload-instances.json"
python -B tools/migrate_upload_layout.py --root "C:\example\dChatroom" --instances "C:\example\upload-instances.json" --apply --writers-stopped
```

The tool verifies file bytes and access restrictions, retains originals and an inventory in `data/.uploads-layout-rollback/`, and publishes authority in `data/.uploads-authority.json` only after verification. Both are outside served upload roots. Derek owns the authority record. The cutover and rollback commands update it, and Derek removes it after legacy fallback is retired. Derek also owns the backup and removes it after the next verified release.

If the copy stops before publication, the legacy root stays selected or default access stops if the layout requires recovery. Preserve the backup and interrupted destination for inspection. The tool refuses to overwrite an existing destination. After publication, keep the authority record in place. A missing destination, an invalid authority record, a missing authority record with rollback data still present, or a different default owner stops default access.

## Rollback

Use the same inventory and stop every writer again. The tool restores the current set of uploads, including new files, deletions and expiries. It removes a legacy copy of a deleted upload only after checking it against the preserved backup. A filename collision or unknown legacy file stops rollback before it changes authority.

```powershell
python -B tools/migrate_upload_layout.py --root "C:\example\dChatroom" --instances "C:\example\upload-instances.json" --rollback --writers-stopped
```

Before resuming writers, verify original and later upload URLs, an MCP attachment path, and an archived Job attachment. The tool preserves the new directory and the rollback inventory after rollback.

Run the shared disposable suite for these checks:

```powershell
python -B -m unittest tests.test_upload_layout tests.test_upload_migration tests.test_upload_continuity
```
