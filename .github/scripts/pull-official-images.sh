#!/usr/bin/env bash
# Pulls Docker Official Images for CI and prints the registry they came from.
#
#   pull-official-images.sh IMAGE:TAG...
#
# Amazon ECR Public first. It refuses pulls (429, "Data limit exceeded") when the address of a
# shared runner has used up its allowance, so after one pause and a second try the images come
# from Docker Hub. All of them come from one registry: the Dockerfile takes one for them all.
set -euo pipefail

if [ $# -eq 0 ]; then
  echo "usage: $0 IMAGE:TAG..." >&2
  exit 2
fi

pull_all() {
  local registry=$1 image
  shift
  for image in "$@"; do
    docker pull "$registry/$image" >&2 || return 1
  done
}

for registry in public.ecr.aws/docker/library docker.io/library; do
  for try in 1 2; do
    if pull_all "$registry" "$@"; then
      echo "$registry"
      exit 0
    fi
    echo "::warning::Pulling $* from $registry failed (try $try of 2)." >&2
    if [ "$try" -eq 1 ]; then
      sleep "${PULL_RETRY_PAUSE:-30}"
    fi
  done
done
echo "::error::No registry served $*." >&2
exit 1
