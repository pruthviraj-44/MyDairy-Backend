#!/usr/bin/env sh
# Nightly PostgreSQL backup, keeps 14 days. Run from cron on the VPS, e.g.:
#   15 2 * * *  /opt/mydairy/deploy/vps/backup.sh >> /var/log/mydairy-backup.log 2>&1
# Restore:  gunzip -c backups/mydairy-YYYY-MM-DD.sql.gz | docker compose exec -T db psql -U mydairy -d mydairy
# Copy the backups folder off the VPS too (another server, or object storage): a backup on the same disk is not enough.
set -eu
cd "$(dirname "$0")"
mkdir -p backups
file="backups/mydairy-$(date +%F).sql.gz"
docker compose exec -T db pg_dump -U mydairy -d mydairy --no-owner | gzip > "$file.tmp"
mv "$file.tmp" "$file"
find backups -name 'mydairy-*.sql.gz' -mtime +14 -delete
echo "$(date -Is) backup written: $file ($(du -h "$file" | cut -f1))"
