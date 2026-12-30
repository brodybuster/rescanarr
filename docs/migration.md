# Scanner database migration and cutover

The standalone Scanner backup is the historical source of record. Migration uses the snapshot, movie search summaries and states, original basenames, all posting attempts, download IDs, pacing and retry fields, and the import reconciliation checkpoint from that backup. It does not infer missing destination IDs, override decisions or candidate reasons from NFO files. The old Rescanarr upgrade database is kept with the previous appdata for rollback. The unified worker begins with clean upgrade history and still uses Radarr’s existing last-search timestamps.

The command opens the source read-only. It validates the Scanner schema and relationships, compares destination records against the source, and commits the import in one SQLite transaction. If the same backup contents are supplied again, it identifies the existing pass. A different snapshot cannot replace recovery data already present. NFO reconstruction is independently repeatable and reads committed records.

For the verified Roadrunner container names, volume, ports and copy-paste commands, see the [Roadrunner runbook](roadrunner.md).

## Production cutover for operator review

Use an explicitly approved unified image and keep the old services and appdata available until you approve their retirement.

1. Stop both old workers. Keep Radarr and SABnzbd running. Save both workers’ Compose configurations and appdata. Record any outstanding old Rescanarr upgrade work in Radarr and let it settle before enabling the unified worker. The migration ledger includes the Scanner attempts.
2. Retain the original Scanner SQLite database and outcome directories. With its worker stopped, create a fresh consistent backup using SQLite on a host with access to the source. Substitute the actual paths.

   ```sh
   sqlite3 -readonly /path/to/scanner-state/scan.sqlite3 '.backup /secure/staging/scan-backup.sqlite3'
   sqlite3 -readonly /secure/staging/scan-backup.sqlite3 'PRAGMA integrity_check;'
   ```

3. Configure the unified Compose project with a fresh `RESCANARR_APPDATA` directory and with the same Radarr instance, movie IDs, and SABnzbd instance as the Scanner. The source SQLite file contains no independently verifiable Radarr instance ID. The operator identifies that instance by setting `RADARR_URL`. Start with preview settings and set `RESCANARR_ALLOW_RADARR_RETRIES` to match the configuration you intend to retain. Mount the backup read-only outside the appdata directory.

   ```sh
   docker compose config --quiet
   docker compose run --rm --no-deps -T \
     -v /secure/staging/scan-backup.sqlite3:/migration/scan-backup.sqlite3:ro \
     rescanarr python /app/cli.py recovery migrate --source /migration/scan-backup.sqlite3
   docker compose run --rm --no-deps -T rescanarr python /app/cli.py recovery status
   docker compose run --rm --no-deps -T rescanarr python /app/cli.py recovery attempt-report > recovery-attempts.csv
   docker compose run --rm --no-deps -T rescanarr python /app/cli.py recovery rebuild-nfos
   ```

4. Compare the reported snapshot totals, movie outcomes, failed and outstanding download IDs, and NFO inventory to the fresh source. Keep successful, no-candidate and failed-download counts distinct. Rerun the same migration against that source to verify it identifies the existing pass without copying additional rows. Review the dashboard and API in preview before enabling submissions.
5. After approval to resume recovery, set `RESCANARR_MODE=recovery` and `RESCANARR_EXECUTION=active` in the Compose environment and recreate only the unified service. Confirm the saved pass ID and pending movie counts, the set of outstanding download IDs, and Radarr import reconciliation. The next search must honor the saved pacing and queue gate. Verify that it takes previously pending or explicitly eligible fallback work. Leave the old workers stopped.
6. Retire the old workers only after operator review of the resumed pass and its submission and import history. Retain the original backup and outcome files according to your retention policy.

### Rollback

Stop the unified worker and retain its entire appdata directory. Compare its attempt report with Radarr queue and history, including ambiguous grabs and downloads still awaiting import. Resolve or account for post-cutover attempts and any new imports before resuming an old worker, whose database predates those actions. Keep the source and destination database files separate. Restoring a worker or its database leaves media replacements already imported by Radarr in place. Recover files through your existing media backups or Radarr recycle bin if needed.

### Development backup baseline

The supplied development backup contains 2,797 snapshot movies, with 1,086 marked searched and 1,711 pending. It contains 1,084 attempt records, 1,089 saved basenames, 1,034 recorded movie successes, and one outstanding queued download. Its 1,085 reconstructed NFOs matched the separately supplied outcome files byte for byte. The reference directory has one additional success note for Radarr movie 1555. The backup still records that attempt as queued, so migration keeps it outstanding for live reconciliation. Use the fresh cutover backup for production totals.
