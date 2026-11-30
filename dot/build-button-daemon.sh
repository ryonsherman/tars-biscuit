#!/bin/bash
# Cross-compile the static armv7 (musl-friendly) button daemon for TECHO5 Alpine Linux.
set -e
cd "$(dirname "$0")"
CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -ldflags "-s -w" -o button-daemon-bin button-daemon.go
ls -l button-daemon-bin
