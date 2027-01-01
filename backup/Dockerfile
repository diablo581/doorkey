# Same image as the `db` service, so pg_dump always matches the server's
# major version. tar and gzip are already in it.
FROM postgres:16-alpine

COPY entrypoint.sh /usr/local/bin/backup-entrypoint.sh
RUN chmod +x /usr/local/bin/backup-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/backup-entrypoint.sh"]
