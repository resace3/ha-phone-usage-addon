#!/usr/bin/with-contenv bashio
# shellcheck shell=bash

export PU_TOKEN="$(bashio::config 'token')"
export PU_RETENTION_DAYS="$(bashio::config 'retention_days_raw')"
export PU_PUBLISH_SENSORS="$(bashio::config 'publish_sensors')"
export PU_LOG_LEVEL="$(bashio::config 'log_level')"
export PU_DB="/config/phone_usage.db"

if bashio::config.is_empty 'token'; then
    bashio::log.warning "No ingest token set — the ingest endpoint will reject every request."
fi

bashio::log.info "Starting Phone Usage Collector..."
exec python3 /opt/phone_usage/main.py
