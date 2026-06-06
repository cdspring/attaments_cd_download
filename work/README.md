# Latest PDF attachment download

This script replaces direct attachment-table file lookup with:

1. Get only `busi_id` from the database.
2. Call `/common/attachments/list?busiId={busi_id}`.
3. Pick the attachment whose `filename` contains `pdf` and whose `createtime` is greatest.
4. Build `/common/attachments/download?id={id}&shardKey={shardKey}&thumbnail=`.
5. Download through Chrome CDP.

## Run with a known busi_id

```powershell
python work\download_latest_pdf_attachment.py --busi-id 68953 --download-dir work\downloads
```

## Run with database lookup

The SQL should return `busi_id`, `busiId`, or exactly one column.

```powershell
python work\download_latest_pdf_attachment.py `
  --mysql-url "mysql://127.0.0.1:3306/your_db?charset=utf8mb4" `
  --mysql-user "root" `
  --mysql-password "password" `
  --sql "select busi_id from your_table where id = %s" `
  --param "123" `
  --download-dir work\downloads
```

## Chrome CDP requirement

Chrome must be running with remote debugging enabled, for example:

```powershell
chrome.exe --remote-debugging-port=9222
```

If your browser uses another CDP endpoint, pass:

```powershell
--cdp-url http://127.0.0.1:9223
```
