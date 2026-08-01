ARG BUILD_FROM
FROM $BUILD_FROM

# Deliberately dependency-free: stdlib http.server + sqlite3 only. Nothing to
# compile on aarch64, so the on-device build cannot fail on a missing wheel.

COPY app /opt/phone_usage
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
