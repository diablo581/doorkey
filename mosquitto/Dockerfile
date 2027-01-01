FROM eclipse-mosquitto:2

# Wraps the base image's entrypoint so a reissued TLS certificate (made by
# the `pki` compose service) is picked up automatically - see entrypoint.sh.
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["/usr/sbin/mosquitto", "-c", "/mosquitto/config/mosquitto.conf"]
