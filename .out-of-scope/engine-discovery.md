# Automatic discovery of inference engines

The host agent watches the engines listed in its configuration. It does not look for installed or running engines by itself.

## Why this is out of scope

The front door, Berth, owns workloads, engine choice and loading ([ADR 0007](../docs/adr/0007-the-front-door-owns-workloads.md)). One `berth` entry in `agent.yml` reports everything it has loaded and every workload, so little is left for discovery to find.

A discovered engine would still need an entry by hand for its key, its `front_door` and its model mappings, and only engines with an adapter could be read. Finding processes, ports and installations on three systems, without duplicates, without sending a key to the wrong endpoint and without counting Berth's own engine processes twice, is a lot to build and keep safe for that.

It is not a request for Berth either. Berth owns every engine it fronts and starts most of them itself, from its own configuration.

What discovery was meant to prevent is a loaded model that nobody watches. A warning when the host with the serving tier lists no engines covers that (#309).

Many installs without a front door would be a reason to look at this again.

## Prior requests

- #217: "Host agent: automatically discover installed and running inference engines"
